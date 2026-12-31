"""仅由本机合成测试在专用实验库构造独立证据，禁止从真实报告自证。"""


def prepare(q, org, clinical, hosts):
    q.execute("""CREATE SCHEMA proof;
        CREATE TABLE proof.institution(business_institute text,clinical_institute text,
          valid_from timestamptz,valid_until timestamptz);
        CREATE TABLE proof.host_stay(institute_id text,patient_id text,visit_id text);
        CREATE TABLE proof.report_owner(interface_name text,event_id text,source_key_hash text,
          institute_id text,patient_id text,visit_id text,payload_sha256 text);
        GRANT USAGE ON SCHEMA proof,cache,sync_material TO ward_evidence_ro;
        GRANT SELECT ON ALL TABLES IN SCHEMA proof,cache,sync_material TO ward_evidence_ro""")
    q.execute(
        "INSERT INTO proof.institution VALUES(%s,%s,'2030-01-01','2035-01-01')",
        (org, clinical),
    )
    q.executemany("INSERT INTO proof.host_stay VALUES(%s,%s,%s)", hosts)
