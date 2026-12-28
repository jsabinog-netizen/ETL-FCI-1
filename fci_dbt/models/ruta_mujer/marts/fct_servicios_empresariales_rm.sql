-- Grano: 1 fila = 1 servicio prestado a empresa (id de Servicios_Empresariales_RutaM).
-- Alimenta la página de Servicios Empresariales en Ruta Mujer:
--   - Empresas únicas atendidas y empresas nuevas del mes
--   - Acumulados de Diagnóstico empresarial, Plan de acción y Análisis de vacantes
--   - Matriz mensual de empresas vs. servicios y consolidado histórico por empresa
-- Nota: no filtra registros de prueba; deben eliminarse en Zoho (borrados.py los propaga).

with empresas_id as (
    select *
    from {{ ref('stg_pre_registro_empresarial') }}
    qualify row_number() over (
        partition by id
        order by modified_time desc nulls last, created_time desc nulls last
    ) = 1
),
empresas_nit as (
    select *
    from empresas_id
    where nit is not null
    qualify row_number() over (
        partition by nit
        order by modified_time desc nulls last, id desc
    ) = 1
),
base as (
    select
        s.* replace (
            date(s.created_time) as created_time,
            date(s.modified_time) as modified_time,
            date(s._loaded_at) as _loaded_at
        ),
        coalesce(s.fecha_servicio, date(s.created_time)) as fecha_evento,

        -- Identificación y atributos canónicos de la empresa (con fallback al texto del servicio)
        coalesce(e.id, n.id, s.empresa_id) as empresa_registro_id,
        coalesce(e.nit, n.nit, s.empresa_nit_lookup, concat('sin-nit-', s.id)) as nit_empresa,
        coalesce(e.nombre_de_la_empresa, n.nombre_de_la_empresa, s.nombre_empresa_raw, 'Sin nombre') as empresa,
        coalesce(nullif(trim(e.sector_normalizado), ''), nullif(trim(n.sector_normalizado), ''), nullif(trim(s.sector_economico), ''), 'Sin información') as sector_normalizado,
        coalesce(e.tama_o_de_la_empresa, n.tama_o_de_la_empresa, 'Sin información') as tamano_empresa,
        coalesce(nullif(initcap(s.ciudad), ''), initcap(e.ciudad_municipio_principal), initcap(n.ciudad_municipio_principal), 'Sin información') as ciudad_empresa,
        coalesce(nullif(initcap(s.departamento), ''), initcap(e.departamento), initcap(n.departamento), 'Sin información') as departamento_empresa,

        -- Etiqueta con prefijo numérico para ordenar ejes en Power BI
        case s.tipo_servicio
            when 'diagnóstico empresarial' then '1. Diagnóstico empresarial'
            when 'plan de acción'          then '2. Plan de acción'
            when 'análisis de vacantes'    then '3. Análisis de vacantes'
            else '4. Otro / Sin clasificar'
        end as tipo_servicio_display,

        -- Flags BOOL para medidas DAX
        coalesce(s.tipo_servicio = 'diagnóstico empresarial', false) as es_diagnostico,
        coalesce(s.tipo_servicio = 'plan de acción', false) as es_plan_accion,
        coalesce(s.tipo_servicio = 'análisis de vacantes', false) as es_analisis_vacantes
    from {{ ref('stg_servicios_empresariales_rutam') }} s
    left join empresas_id e on s.empresa_id = e.id
    left join empresas_nit n on e.id is null and s.empresa_nit_lookup = n.nit
),
con_primera_atencion as (
    select
        *,
        min(fecha_evento) over (partition by nit_empresa) as primera_fecha_servicio_empresa,
        row_number() over (
            partition by nit_empresa
            order by fecha_evento asc nulls last, created_time asc nulls last, id asc
        ) = 1 as es_primer_servicio_empresa
    from base
)
select
    *,
    coalesce(
        date_trunc(fecha_evento, month) = date_trunc(primera_fecha_servicio_empresa, month),
        false
    ) as es_empresa_nueva_mes,
    case
        when date_trunc(fecha_evento, month) = date_trunc(primera_fecha_servicio_empresa, month)
            then 'Nueva en el mes'
        else 'Recurrente'
    end as condicion_empresa_mes
from con_primera_atencion
