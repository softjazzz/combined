"""仅首次演示时装载；已初始化的演示队列不覆盖。"""

import subprocess
import sys
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

import inpatient as w


def seed():
    with closing(w.connect(w.SOURCE)) as src, src, src.cursor() as q:
        q.execute(
            "SELECT count(*) FROM public.admission_record WHERE institute_id='DEMO_R3'"
        )
        if q.fetchone()[0]:
            raise ValueError("sample_already_present")
        t = datetime.now(w.ZONE).replace(microsecond=0) - timedelta(minutes=20)
        for n, h in enumerate([48, 4, None, None, 200, 120, 48], 1):
            k = ("DEMO_R3", f"DEMO_P{n}", "DEMO_V")
            if h:
                q.execute(
                    """INSERT INTO public.admission_record(institute_id,patient_id,visit_id,document_id,admission_time,last_modified_time,record_content)
                VALUES(%s,%s,%s,'DEMO_ADM',%s,%s,'合成入院记录')""",
                    (*k, t - timedelta(hours=h), t),
                )
            if n in (1, 3, 4):
                q.execute(
                    """INSERT INTO public.inpat_drug_order(institute_id,patient_id,visit_id,order_id,prescribed_time,last_modified_time,order_status,dept_name)
                VALUES(%s,%s,%s,'DEMO_O',%s,%s,'新开','眼科')""",
                    (*k, t - timedelta(hours=36), t),
                )
            if n == 3:
                q.execute(
                    """INSERT INTO public.surgery_record(institute_id,patient_id,visit_id,document_id,record_time,last_modified_time,record_content)
                VALUES(%s,%s,%s,'DEMO_S',%s,%s,'合成手术记录')""",
                    (*k, t, t),
                )
            if n in (6, 7):
                q.execute(
                    """INSERT INTO public.discharge_record(institute_id,patient_id,visit_id,document_id,discharge_time,last_modified_time,record_content)
                 VALUES(%s,%s,%s,'DEMO_D',%s,%s,'合成出院文书')""",
                    (*k, t if n == 6 else None, t),
                )


def check():
    with closing(w.connect(w.TARGET)) as db, db.cursor() as q:
        q.execute(
            "SELECT status FROM ward.roster WHERE institute_id='DEMO_R3' ORDER BY patient_id"
        )
        result = [s for (s,) in q.fetchall()]
        print(result)
        assert result == ["HIGH", "NEW", "C1", "C2", "SILENT", "OUT", "LEAVING"]
        q.execute(
            "SELECT count(*) FROM ward.history WHERE outcome='published' AND source_key[1]='DEMO_R3'"
        )
        assert q.fetchone()[0] == 12
        q.execute(
            "SELECT record_content FROM ward.consultation_record WHERE institute_id='DEMO_R3'"
        )
        assert q.fetchall() == [("合成会诊记录",)]


def main():
    w.init()
    seed()
    cmd = [sys.executable, str(Path(w.__file__))]
    proc = subprocess.Popen(
        cmd + ["watch", "--interval", "2"], stdout=subprocess.PIPE, text=True
    )
    try:
        print(proc.stdout.readline().strip())
        with closing(w.connect(w.SOURCE)) as src, src, src.cursor() as q:
            q.execute("""INSERT INTO public.consultation_record(institute_id,patient_id,visit_id,document_id,record_content,last_modified_time)
            VALUES('DEMO_R3','DEMO_P1','DEMO_V','DEMO_NEW','合成会诊记录',date_trunc('second',now()))""")
        for _ in range(2):
            line = proc.stdout.readline()
            print(line.strip())
            if "'published': 1," in line:
                break
        check()
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    subprocess.run(cmd + ["once"], check=True)
    check()


if __name__ == "__main__":
    main()
