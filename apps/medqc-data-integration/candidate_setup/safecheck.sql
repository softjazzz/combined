-- 由维护事务执行。仅接受全缺或全部为标准可空 text。
DO $safecheck$
DECLARE
    cols text[] := ARRAY[
        'surgery_method','surgeon','surgery_nurse','anesthesiologist',
        'surgeon_statement','anesthesiologist_statement','surg_nurse_statement'
    ];
    present integer;
    compatible boolean;
BEGIN
    LOCK TABLE cdm.surgery_safecheck_record IN ACCESS EXCLUSIVE MODE;
    SELECT count(*), bool_and(atttypid='pg_catalog.text'::regtype AND atttypmod=-1
        AND NOT attnotnull AND NOT atthasdef AND attgenerated='' AND attidentity=''
        AND attcollation='pg_catalog."default"'::regcollation)
    INTO present, compatible FROM pg_catalog.pg_attribute
    WHERE attrelid='cdm.surgery_safecheck_record'::regclass
      AND attname=ANY(cols) AND attnum>0 AND NOT attisdropped;
    IF present=0 THEN
        ALTER TABLE cdm.surgery_safecheck_record
            ADD COLUMN surgery_method text,
            ADD COLUMN surgeon text,
            ADD COLUMN surgery_nurse text,
            ADD COLUMN anesthesiologist text,
            ADD COLUMN surgeon_statement text,
            ADD COLUMN anesthesiologist_statement text,
            ADD COLUMN surg_nurse_statement text;
    ELSIF present<>cardinality(cols) OR NOT compatible THEN
        RAISE EXCEPTION 'safecheck_partial_or_conflicting_columns';
    END IF;
END $safecheck$;
