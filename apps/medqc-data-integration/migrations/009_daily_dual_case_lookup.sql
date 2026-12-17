-- 日常病程按住院逐份比对，只为两个日常病程来源维护索引。
CREATE INDEX IF NOT EXISTS daily_dual_case_lookup ON cache_raw.source_record
    (interface_name, (payload->>'institute_id'), (payload->>'patient_id'), (payload->>'visit_id'))
    WHERE interface_name IN ('web.daily_course_record', 'clinical.public.daily_course_record');
