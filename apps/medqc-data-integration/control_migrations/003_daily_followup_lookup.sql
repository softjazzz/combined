-- 按关闭出院日查两个发布依赖，限制日常补缺队列扫描范围。
CREATE INDEX IF NOT EXISTS daily_followup_publish_lookup ON sync_control.job_unit
    ((record_json->>'source_date'), (record_json->>'interface_name'), job_id)
    WHERE record_json->>'phase'='publish'
      AND record_json->>'interface_name' IN ('web.mr','web.daily_course_record');
