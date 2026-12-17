"""只读取已发布底册对应的就诊索引，生成可冻结的六键绑定。"""

import csv
import io
import re
from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import date

from medqc_ingest import clinical_roster as roster
from medqc_ingest.clinical_daily import require
from medqc_ingest.control.models import ControlError
from medqc_ingest.domain import ErrorKind, canonical_json, sha256_hex
from medqc_ingest.repositories.postgres import _connect


@dataclass(frozen=True)
class VisitIndexPolicy:
    business_institute: str
    clinical_institute: str
    first_discharge_day: str
    target: str
    approval_ref: str

    @classmethod
    def load(cls, value):
        try:
            policy = cls(**value)
            if not all(
                isinstance(v, str) and v and len(v) <= 256 and v.strip() == v and v.isprintable()
                for v in asdict(policy).values()
            ) or not (
                policy.clinical_institute != "机构号"
                and policy.target in {"isolated", "formal"}
                and date.fromisoformat(policy.first_discharge_day).isoformat()
                == policy.first_discharge_day
                and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", policy.approval_ref)
            ):
                raise ValueError
        except (TypeError, ValueError):
            raise ControlError("configuration_error", "four_visit_index_policy", 503) from None
        return policy

    def digest(self):
        return sha256_hex(canonical_json(["clinical-visit-index-v1", asdict(self)]))


def binding_csv(settings, cases, policy):
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow((*roster.CASE_FIELDS, *roster.NATIVE_FIELDS))
    pairs = sorted((p, v) for inst, p, v in cases if inst == policy.business_institute)
    if pairs:
        patients, visits = zip(*pairs, strict=True)
        with (
            closing(
                _connect(settings, ErrorKind.SOURCE_CONNECT, "visit_index_connect", readonly=True)
            ) as conn,
            conn.cursor() as q,
        ):
            q.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            q.execute("SET LOCAL statement_timeout='15s'")
            q.execute("SELECT current_database(),current_setting('transaction_read_only')")
            require(q.fetchone() == (settings.database, "on"), "visit_index_readonly")
            q.execute(
                "SELECT DISTINCT i.institute_id,i.patient_id,i.visit_id "
                "FROM cache.clinical_patient_visit_cache_data i "
                "JOIN unnest(%s::text[],%s::text[]) k(p,v) "
                "ON i.patient_id=k.p AND i.visit_id=k.v "
                "WHERE i.institute_id=%s ORDER BY 1,2,3",
                (list(patients), list(visits), policy.clinical_institute),
            )
            for inst, p, v in q.fetchall():
                case = (policy.business_institute, p, v)
                require(case in cases and inst == policy.clinical_institute, "visit_index_scope")
                writer.writerow((*case, inst, p, v))
    return stream.getvalue().encode("utf-8")
