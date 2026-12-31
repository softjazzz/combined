"""离线合成源结构与只读适配器。仅使用试验已知列，不假设客户机列齐备。"""


def source_view(q, table, kind, clock, dest, pk, fields, cache):
    keys = (*pk[:3], pk[3] if len(pk) > 3 else "document_id")
    q.execute("CREATE SCHEMA IF NOT EXISTS observed")
    if cache:
        q.execute("""CREATE SCHEMA IF NOT EXISTS cache_raw;
        CREATE TABLE IF NOT EXISTS cache_raw.source_record(
          interface_name text, source_key text, payload jsonb NOT NULL,
          first_seen_at timestamptz NOT NULL, PRIMARY KEY(interface_name,source_key))""")
        # Cache 在隔离库采用已按合同投影的 JSON，不能按患者单键关联。
        cols = ",".join(f"payload->>'{k}' AS {k}" for k in keys)
        remove = [
            *keys,
            clock,
            "last_modified_datetime",
            "submit_datetime",
            "is_deleted",
        ]
        native = f"""SELECT {cols},(payload->>'{clock}')::timestamptz,
          first_seen_at,(payload->>'submit_datetime')::timestamptz,
          (payload->>'last_modified_datetime')::timestamptz,
          coalesce((payload->>'is_deleted')::boolean,false),
          payload-ARRAY[{",".join(repr(k) for k in remove)}],source_key
          FROM cache_raw.source_record WHERE interface_name='web.{table}'"""
    else:
        # 正文、状态与时间分列。record_time 不得代替 round_time 或 consultation_time。
        allowed = {
            "record_content",
            "document_title",
            "document_status",
            "order_status",
            "visit_type",
            "drug_type",
            "drug_frequency",
            "generic_name",
            "single_dose",
            "single_dose_unit",
            "dept_name",
            "ward_name",
            "order_type",
            "order_name",
            "repeat_indicator",
            "surgery_process",
            "anesthesia_method",
        }
        attrs = sorted(allowed.intersection(fields))
        columns = list(keys) + attrs
        clocks = list(
            dict.fromkeys([clock, "record_time", "submit_time", "last_modified_time"])
        )
        q.execute(f"""CREATE TABLE IF NOT EXISTS public.{table}(
        {",".join(k + " text" for k in columns)}, {",".join(c + " timestamptz" for c in clocks)},
        is_deleted bit NOT NULL DEFAULT B'0',PRIMARY KEY({",".join(keys)}))""")
        for col in attrs:
            q.execute(f"ALTER TABLE public.{table} ADD COLUMN IF NOT EXISTS {col} text")
        attrs_sql = ",".join(f"'{col}',{col}" for col in attrs)
        native = f"""SELECT {",".join(keys)},{clock},record_time,submit_time,last_modified_time,
         is_deleted=B'1',jsonb_strip_nulls(jsonb_build_object({attrs_sql})) FROM public.{table}"""
    extra = ",NULL::text AS origin" if cache else ""
    q.execute(
        f"CREATE OR REPLACE VIEW observed.{table} AS SELECT *{extra} FROM fixture.{table} UNION ALL {native}"
    )
