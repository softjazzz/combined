"""标准演示模式内置高质量合成病区数据集（100% 虚构病例，零真实 PII，完整覆盖入院→手术→查房→危急值/会诊→MDT→出院全周期）。"""
from __future__ import annotations

from functools import lru_cache
from typing import Any

from .pack_contract import CONTRACT_VERSION, DemoPackManifest, validate_demo_pack_manifest

STD_INSTITUTE_ID = "DEMO_STD_HOSP"
WARD_SURGERY_ID = "demo_ward_surgery_a"
WARD_MEDICINE_ID = "demo_ward_medicine_b"


def _base_case(
    *,
    patient_id: str,
    visit_id: str,
    name: str,
    sex: str,
    age: int,
    bed_no: str,
    dept: str,
    admission_dt: str,
    discharge_dt: str | None = None,
    attending: str = "张维明",
    resident: str = "林思远",
    chief: str = "陈德华",
) -> dict[str, Any]:
    return {
        "institute_id": STD_INSTITUTE_ID,
        "patient_id": patient_id,
        "visit_id": visit_id,
        "name": name,
        "patient_name": name,
        "sex": sex,
        "age": str(age),
        "age_year": str(age),
        "bed_no": bed_no,
        "mr_no": f"DEMO-{visit_id}",
        "inpat_no": f"DEMO-{visit_id}",
        "admission_dept_name": dept,
        "discharge_dept_name": dept if discharge_dt else None,
        "dept_name": dept,
        "admission_datetime": admission_dt,
        "admission_time": admission_dt,
        "discharge_datetime": discharge_dt,
        "discharge_time": discharge_dt,
        "patient_status": "出院" if discharge_dt else "在院",
        "leaving_hospital_way": "医嘱离院" if discharge_dt else None,
        "attending_doctor": attending,
        "resident_doctor": resident,
        "chief_doctor": chief,
        "update_time": admission_dt,
    }


def _build_surgery_ward_tables() -> dict[str, list[dict[str, Any]]]:
    """肝胆胰外科演示病区（5 例全周期合成病历，默认锚点 Day 4 = 2026-04-04 09:30）。"""
    dept = "肝胆胰外科"
    # 01床 沈明远：胆囊结石伴急性胆囊炎，04-01入院，04-02手术，04-04术后第2天（新检验/超声/上级查房），04-05术后第3天拔管，04-06出院准备，04-07出院
    p1 = ("DEMO_P001", "DEMO_V001")
    # 02床 周婉清：肝门部胆管占位（MDT + 危急值 + 多科会诊 + Day 5 病理回报）
    p2 = ("DEMO_P002", "DEMO_V002")
    # 03床 陆建国：急性胆源性胰腺炎（Day 4 待回检验 + Day 5 CT/淀粉酶新报告回报）
    p3 = ("DEMO_P003", "DEMO_V003")
    # 05床 何素兰：肝右叶血管瘤（Day 4 术前准备/麻醉会诊 -> Day 5 手术转术后当日）
    p5 = ("DEMO_P005", "DEMO_V005")
    # 06床 顾承志：胆总管结石（Day 5 08:00 未来新入院！Day 4 必须完全不可见）
    p6 = ("DEMO_P006", "DEMO_V006")

    def _k(pair: tuple[str, str]) -> dict[str, str]:
        return {"institute_id": STD_INSTITUTE_ID, "patient_id": pair[0], "visit_id": pair[1]}

    return {
        "inpat_registration": [
            _base_case(
                patient_id=p1[0], visit_id=p1[1], name="沈明远", sex="男", age=58,
                bed_no="01床", dept=dept,
                admission_dt="2026-04-01T10:00:00", discharge_dt="2026-04-07T10:00:00",
            ),
            _base_case(
                patient_id=p2[0], visit_id=p2[1], name="周婉清", sex="女", age=64,
                bed_no="02床", dept=dept,
                admission_dt="2026-04-02T14:00:00", discharge_dt=None,
            ),
            _base_case(
                patient_id=p3[0], visit_id=p3[1], name="陆建国", sex="男", age=71,
                bed_no="03床", dept=dept,
                admission_dt="2026-04-01T16:00:00", discharge_dt=None,
            ),
            _base_case(
                patient_id=p5[0], visit_id=p5[1], name="何素兰", sex="女", age=52,
                bed_no="05床", dept=dept,
                admission_dt="2026-04-03T09:00:00", discharge_dt=None,
            ),
            _base_case(
                patient_id=p6[0], visit_id=p6[1], name="顾承志", sex="男", age=45,
                bed_no="06床", dept=dept,
                admission_dt="2026-04-05T08:00:00", discharge_dt=None,
            ),
        ],
        "patient_information": [
            {**_k(p1), "patient_name": "沈明远", "name": "沈明远", "sex": "男", "age": "58"},
            {**_k(p2), "patient_name": "周婉清", "name": "周婉清", "sex": "女", "age": "64"},
            {**_k(p3), "patient_name": "陆建国", "name": "陆建国", "sex": "男", "age": "71"},
            {**_k(p5), "patient_name": "何素兰", "name": "何素兰", "sex": "女", "age": "52"},
            {**_k(p6), "patient_name": "顾承志", "name": "顾承志", "sex": "男", "age": "45"},
        ],
        "diagnosis": [
            {**_k(p1), "diagnosis_id": "dx-1-1", "diagnosis_no": "1", "diagnosis_type": "入院诊断", "diagnosis_main": "1", "main_diag_flag": "1", "diagnosis_code": "K80.001", "diagnosis_name": "胆囊结石伴急性胆囊炎", "diagnosis_time": "2026-04-01T10:30:00"},
            {**_k(p1), "diagnosis_id": "dx-1-2", "diagnosis_no": "2", "diagnosis_type": "入院诊断", "diagnosis_main": "0", "main_diag_flag": "0", "diagnosis_code": "I10.x00", "diagnosis_name": "原发性高血压2级", "diagnosis_time": "2026-04-01T10:30:00"},
            {**_k(p1), "diagnosis_id": "dx-1-dis", "diagnosis_no": "1", "diagnosis_type": "出院诊断", "diagnosis_main": "1", "main_diag_flag": "1", "diagnosis_code": "K80.001", "diagnosis_name": "胆囊结石伴急性胆囊炎（腹腔镜胆囊切除术后）", "diagnosis_time": "2026-04-07T09:30:00"},
            {**_k(p2), "diagnosis_id": "dx-2-1", "diagnosis_no": "1", "diagnosis_type": "入院诊断", "diagnosis_main": "1", "main_diag_flag": "1", "diagnosis_code": "D37.601", "diagnosis_name": "肝门部胆管占位性病变伴梗阻性黄疸", "diagnosis_time": "2026-04-02T14:30:00"},
            {**_k(p3), "diagnosis_id": "dx-3-1", "diagnosis_no": "1", "diagnosis_type": "入院诊断", "diagnosis_main": "1", "main_diag_flag": "1", "diagnosis_code": "K85.100", "diagnosis_name": "急性胆源性胰腺炎", "diagnosis_time": "2026-04-01T16:30:00"},
            {**_k(p5), "diagnosis_id": "dx-5-1", "diagnosis_no": "1", "diagnosis_type": "入院诊断", "diagnosis_main": "1", "main_diag_flag": "1", "diagnosis_code": "D18.001", "diagnosis_name": "肝右叶海绵状血管瘤", "diagnosis_time": "2026-04-03T09:30:00"},
            {**_k(p6), "diagnosis_id": "dx-6-1", "diagnosis_no": "1", "diagnosis_type": "入院诊断", "diagnosis_main": "1", "main_diag_flag": "1", "diagnosis_code": "K80.500", "diagnosis_name": "胆总管结石伴胆管炎", "diagnosis_time": "2026-04-05T08:30:00"},
        ],
        "admission_record": [
            {**_k(p1), "document_id": "adm-1", "document_title": "入院记录", "dept_name": dept, "admission_datetime": "2026-04-01T10:00:00", "record_datetime": "2026-04-01T12:00:00", "submit_datetime": "2026-04-01T12:15:00", "document_status": "已提交", "record_content": "主诉：反复右上腹绞痛伴发热2天。现病史：患者2天前饱餐后突发右上腹持续性胀痛伴阵发性加剧，放射至右肩背部，伴低热38.1℃，无黄疸。查体：T 37.9℃，BP 134/82mmHg，墨菲征阳性。初步诊断：胆囊结石伴急性胆囊炎；原发性高血压2级。"},
            {**_k(p2), "document_id": "adm-2", "document_title": "入院记录", "dept_name": dept, "admission_datetime": "2026-04-02T14:00:00", "record_datetime": "2026-04-02T16:00:00", "submit_datetime": "2026-04-02T16:15:00", "document_status": "已提交", "record_content": "主诉：皮肤巩膜黄染伴纳差半月。现病史：患者半月前无明显诱因出现皮肤巩膜进行性黄染、尿色加深、皮肤瘙痒，外院超声提示肝内外胆管扩张、肝门区低回声占位。查体：全身皮肤巩膜中度黄染，上腹轻压痛，无反跳痛。"},
            {**_k(p3), "document_id": "adm-3", "document_title": "入院记录", "dept_name": dept, "admission_datetime": "2026-04-01T16:00:00", "record_datetime": "2026-04-01T18:00:00", "submit_datetime": "2026-04-01T18:20:00", "document_status": "已提交", "record_content": "主诉：上腹部剧烈疼痛伴恶心呕吐12小时。现病史：进食油腻后突发上腹持续性钝痛并向腰背部放射，急查血淀粉酶 980 U/L，诊断急性胆源性胰腺炎入院保守治疗。"},
            {**_k(p5), "document_id": "adm-5", "document_title": "入院记录", "dept_name": dept, "admission_datetime": "2026-04-03T09:00:00", "record_datetime": "2026-04-03T11:00:00", "submit_datetime": "2026-04-03T11:20:00", "document_status": "已提交", "record_content": "主诉：体检发现肝右叶占位3年，近半年增大伴右上腹隐痛。增强CT提示肝右叶 S6/S7 血管瘤（直径 8.5cm），拟完善术前评估后择期行腹腔镜肝段切除术。"},
            {**_k(p6), "document_id": "adm-6", "document_title": "入院记录", "dept_name": dept, "admission_datetime": "2026-04-05T08:00:00", "record_datetime": "2026-04-05T08:50:00", "submit_datetime": "2026-04-05T09:00:00", "document_status": "已提交", "record_content": "主诉：右上腹痛伴寒战高热1天。MRCP 示胆总管下段结石嵌顿伴胆管扩张，拟急诊评估 ERCP 取石治疗。"},
        ],
        "first_course_record": [
            {**_k(p1), "document_id": "fc-1", "document_title": "首次病程记录", "record_datetime": "2026-04-01T13:30:00", "submit_datetime": "2026-04-01T13:45:00", "document_status": "已提交", "record_content": "患者急性胆囊炎诊断明确，拟予头孢曲松抗感染、解痉补液，完善术前检查后明日行腹腔镜胆囊切除术。"},
            {**_k(p2), "document_id": "fc-2", "document_title": "首次病程记录", "record_datetime": "2026-04-02T17:00:00", "submit_datetime": "2026-04-02T17:15:00", "document_status": "已提交", "record_content": "肝门部胆管占位合并梗阻性黄疸，拟完善增强 MRI、CA19-9 及多学科会诊，评估胆道引流及手术切除可行性。"},
            {**_k(p3), "document_id": "fc-3", "document_title": "首次病程记录", "record_datetime": "2026-04-01T19:00:00", "submit_datetime": "2026-04-01T19:15:00", "document_status": "已提交", "record_content": "急性胆源性胰腺炎，予禁食水、胃肠减压、奥美拉唑抑酸、生长抑素抑酶及补液支持，严密监测血淀粉酶及电解质。"},
            {**_k(p5), "document_id": "fc-5", "document_title": "首次病程记录", "record_datetime": "2026-04-03T12:30:00", "submit_datetime": "2026-04-03T12:45:00", "document_status": "已提交", "record_content": "肝右叶巨大血管瘤有手术指征，完善心肺功能评估及麻醉科术前会诊，拟 4月5日 择期手术。"},
            {**_k(p6), "document_id": "fc-6", "document_title": "首次病程记录", "record_datetime": "2026-04-05T09:10:00", "submit_datetime": "2026-04-05T09:15:00", "document_status": "已提交", "record_content": "胆总管结石伴胆管炎，立即抗感染、补液，请消化内镜中心评估 ERCP 急诊取石指征。"},
        ],
        "surgery_record": [
            {**_k(p1), "document_id": "surg-1", "document_title": "腹腔镜胆囊切除术手术记录", "surgery_name": "腹腔镜胆囊切除术", "surgical_level": "三级", "surgeon": "张维明", "surgery_begin_time": "2026-04-02T09:30:00", "surgery_end_time": "2026-04-02T10:50:00", "record_datetime": "2026-04-02T11:30:00", "submit_datetime": "2026-04-02T11:45:00", "document_status": "已提交", "record_content": "全麻下顺利行腹腔镜胆囊切除术，术中见胆囊充血水肿，解剖 Calot 三角清晰，夹闭切断胆囊管及胆囊动脉，出血约 20ml，温氏孔放置腹腔引流管1根，安返病房。"},
            # 05床何素兰：Day 5 09:00-11:30 手术 -> Day 4 无手术(非术后)，Day 5 09:30 仍在术中/刚结束，推进到 Day 5 12:00 或 Day 6 可见术后天数变化！
            {**_k(p5), "document_id": "surg-5", "document_title": "腹腔镜肝段切除术手术记录", "surgery_name": "腹腔镜肝右叶血管瘤切除术", "surgical_level": "四级", "surgeon": "陈德华", "surgery_begin_time": "2026-04-05T08:00:00", "surgery_end_time": "2026-04-05T09:20:00", "record_datetime": "2026-04-05T09:25:00", "submit_datetime": "2026-04-05T09:28:00", "document_status": "已提交", "record_content": "全麻下行腹腔镜肝右叶血管瘤切除术，过程顺利，术中出血约 120ml，未输血，创面止血确切，放置腹腔引流管1根。"},
        ],
        "anesthesia_record": [
            {**_k(p1), "document_id": "anes-1", "document_title": "麻醉记录单", "anesthesia_method": "气管插管全身麻醉", "surgery_begin_time": "2026-04-02T09:20:00", "anesthesia_end_time": "2026-04-02T11:05:00", "record_datetime": "2026-04-02T11:10:00", "submit_datetime": "2026-04-02T11:15:00", "document_status": "已提交", "record_content": "全麻过程平稳，生命体征稳定，苏醒良好。"},
            {**_k(p5), "document_id": "anes-5", "document_title": "麻醉记录单", "anesthesia_method": "气管插管全身麻醉", "surgery_begin_time": "2026-04-05T07:50:00", "anesthesia_end_time": "2026-04-05T09:25:00", "record_datetime": "2026-04-05T09:26:00", "submit_datetime": "2026-04-05T09:28:00", "document_status": "已提交", "record_content": "全麻平稳，控制性低中心静脉压，拔管安返病房。"},
        ],
        "postsurg_firstcourse_record": [
            {**_k(p1), "document_id": "psfc-1", "document_title": "术后首次病程记录", "record_datetime": "2026-04-02T12:00:00", "submit_datetime": "2026-04-02T12:15:00", "document_status": "已提交", "record_content": "术后当日神志清楚，生命体征平稳，腹腔引流管通畅，引出淡血性液约 30ml，继续抗感染补液。"},
        ],
        "daily_course_record": [
            {**_k(p1), "document_id": "dc-1-d3", "document_title": "术后第1天日常病程记录", "round_datetime": "2026-04-03T08:30:00", "record_datetime": "2026-04-03T08:45:00", "submit_datetime": "2026-04-03T08:50:00", "document_status": "已提交", "record_content": "术后第1天，患者诉右上腹切口轻微疼痛，已下床活动，未排气。查体：体温 37.1℃，腹软，切口敷料干燥，腹腔引流淡红色液约 25ml。诊疗计划：1. 明日复查血常规、CRP及肝功能；2. 明日完善床旁腹部超声排除腹腔积液；3. 继续头孢曲松抗感染治疗。"},
            {**_k(p1), "document_id": "dc-1-d5", "document_title": "术后第3天日常病程记录", "round_datetime": "2026-04-05T08:40:00", "record_datetime": "2026-04-05T08:55:00", "submit_datetime": "2026-04-05T09:00:00", "document_status": "已提交", "record_content": "术后第3天，患者饮食睡眠可，无腹痛发热，腹腔引流液仅 5ml 淡黄色清亮液，今日予以拔除腹腔引流管，复查血常规及肝功能已恢复正常。明日评估出院。"},
            {**_k(p1), "document_id": "dc-1-d6", "document_title": "术后第4天日常病程记录（出院前评估）", "round_datetime": "2026-04-06T09:00:00", "record_datetime": "2026-04-06T09:15:00", "submit_datetime": "2026-04-06T09:20:00", "document_status": "已提交", "record_content": "术后第4天，一般情况良好，体温正常 36.6℃，切口愈合良好（甲级），无渗液红肿，拟明日（4月7日）办理出院，嘱低脂饮食及1周后门诊复查。"},
            {**_k(p2), "document_id": "dc-2-d3", "document_title": "日常病程记录", "round_datetime": "2026-04-03T09:00:00", "record_datetime": "2026-04-03T09:20:00", "submit_datetime": "2026-04-03T09:25:00", "document_status": "已提交", "record_content": "患者黄疸较前无明显加深，昨日 MRI 提示肝门部胆管占位（Bismuth IIIa型），已申请肿瘤内科及放射科会诊，拟近期组织 MDT 多学科讨论决定 PTCD 减黄与手术方案。"},
            {**_k(p3), "document_id": "dc-3-d3", "document_title": "日常病程记录", "round_datetime": "2026-04-03T08:50:00", "record_datetime": "2026-04-03T09:10:00", "submit_datetime": "2026-04-03T09:15:00", "document_status": "已提交", "record_content": "急性胆源性胰腺炎第3天，上腹痛较入院明显减轻，继续禁食抑酶抑酸，计划明日复查血淀粉酶及上腹部增强 CT 评估胰周渗出情况。"},
            {**_k(p5), "document_id": "dc-5-d3", "document_title": "术前病程记录", "round_datetime": "2026-04-03T15:00:00", "record_datetime": "2026-04-03T15:20:00", "submit_datetime": "2026-04-03T15:30:00", "document_status": "已提交", "record_content": "术前常规检验及心电图无明显手术禁忌，已请麻醉科术前会诊，计划 4月5日 行腹腔镜肝段切除术。"},
        ],
        "senior_course_record": [
            {**_k(p1), "document_id": "sr-1-d4", "document_title": "陈德华主任医师查房记录", "physician_name": "陈德华", "physician_title": "主任医师", "round_datetime": "2026-04-04T08:30:00", "record_datetime": "2026-04-04T08:40:00", "submit_datetime": "2026-04-04T08:45:00", "document_status": "已提交", "record_content": "陈德华主任医师查房查看患者后指示：术后第2天恢复顺利，今晨复查白细胞及 CRP 明显下降，床旁超声未见腹腔积液，可逐步过渡至半流质饮食；明日若引流液小于 10ml 且清亮，可拔除腹腔引流管。"},
            {**_k(p2), "document_id": "sr-2-d4", "document_title": "陈德华主任医师查房记录", "physician_name": "陈德华", "physician_title": "主任医师", "round_datetime": "2026-04-04T08:50:00", "record_datetime": "2026-04-04T09:00:00", "submit_datetime": "2026-04-04T09:05:00", "document_status": "已提交", "record_content": "陈德华主任医师查房指示：昨夜低钾危急值已及时补钾纠偏，结合今日肿瘤科与放射科会诊意见，请尽快完善 MDT 讨论材料，待病理穿刺回报后确定减黄及根治性切除方案。"},
        ],
        "consultation_record": [
            {**_k(p1), "document_id": "con-1-d3", "document_title": "消化内科会诊记录", "consultation_dept": "消化内科", "consultation_time": "2026-04-03T15:30:00", "record_time": "2026-04-03T15:40:00", "submit_datetime": "2026-04-03T15:45:00", "document_status": "已提交", "record_content": "消化内科会诊意见：患者术后肝功轻度异常考虑胆道炎症一过性升高，同意继续目前护肝抗感染方案，48小时后复查肝功能。"},
            {**_k(p2), "document_id": "con-2-d4", "document_title": "肿瘤内科与放射科多学科会诊记录", "consultation_dept": "肿瘤内科", "consultation_time": "2026-04-04T08:15:00", "record_time": "2026-04-04T08:20:00", "submit_datetime": "2026-04-04T08:25:00", "document_status": "已提交", "record_content": "肿瘤内科会诊意见：影像考虑肝门部胆管癌可能（Bismuth IIIa型），建议先行 MDT 讨论并取得病理明确诊断，同步评估 PTCD 减黄降低总胆红素至 50 μmol/L 以下。"},
            {**_k(p5), "document_id": "con-5-d4", "document_title": "麻醉科术前会诊记录", "consultation_dept": "麻醉科", "consultation_time": "2026-04-04T08:40:00", "record_time": "2026-04-04T08:45:00", "submit_datetime": "2026-04-04T08:50:00", "document_status": "已提交", "record_content": "麻醉科会诊意见：ASA II级，心肺功能代偿良好，无明显全麻禁忌，术前禁食水、备血，同意 4月5日 择期全麻手术。"},
        ],
        "crisis_value_record": [
            {**_k(p2), "document_id": "cv-2-d3", "document_title": "危急值报告记录", "item_name": "血清钾(K+)", "result": "2.68", "unit": "mmol/L", "report_time": "2026-04-03T21:15:00", "record_time": "2026-04-03T21:20:00", "submit_datetime": "2026-04-03T21:25:00", "document_status": "已提交", "record_content": "检验科报告危急值：血清钾 2.68 mmol/L（危急值下限 2.8 mmol/L），已立即通知值班医师予静脉及口服补钾，并于次日晨复查电解质。"},
        ],
        "nursing_record": [
            {**_k(p1), "document_id": "nr-1-d4", "document_title": "护理执行记录", "record_datetime": "2026-04-04T08:20:00", "nurse_sign_datetime": "2026-04-04T08:25:00", "submit_datetime": "2026-04-04T08:25:00", "document_status": "已提交", "record_content": "08:00 测体温 36.8℃，血压 126/78mmHg，心率 76次/分，呼吸 18次/分，SpO2 99%。08:05 已遵医嘱静脉滴注头孢曲松钠 2.0g 完成，局部无红肿渗液，患者耐受良好。"},
            {**_k(p2), "document_id": "nr-2-d4", "document_title": "护理执行记录", "record_datetime": "2026-04-04T08:10:00", "nurse_sign_datetime": "2026-04-04T08:15:00", "submit_datetime": "2026-04-04T08:15:00", "document_status": "已提交", "record_content": "07:50 测体温 36.7℃，血压 118/74mmHg，心率 80次/分。昨夜遵医嘱氯化钾补液静滴完成，今晨已采血复查电解质。"},
            {**_k(p3), "document_id": "nr-3-d4", "document_title": "护理执行记录", "record_datetime": "2026-04-04T07:45:00", "nurse_sign_datetime": "2026-04-04T07:50:00", "submit_datetime": "2026-04-04T07:50:00", "document_status": "已提交", "record_content": "07:30 患者诉上腹痛明显缓解，体温 36.9℃，胃肠减压通畅，已采血送检淀粉酶及血常规（待回报）。"},
        ],
        "labtest_master": [
            # 03床 陆建国 Day 4 07:35 采血送检，报告于 Day 5 08:30 才出 -> Day 4 表现为“待回检验”！
            {**_k(p3), "test_id": "lt-3-pending", "order_id": "ord-3-lab-d4", "labtest_subject": "急诊血淀粉酶及电解质复查", "specimen_name": "血清", "apply_datetime": "2026-04-04T07:35:00", "report_datetime": "2026-04-05T08:30:00"},
            {**_k(p1), "test_id": "lt-1-d4", "order_id": "ord-1-lab-d4", "labtest_subject": "血常规+CRP+肝功能", "specimen_name": "静脉血", "apply_datetime": "2026-04-04T06:30:00", "report_datetime": "2026-04-04T07:50:00"},
        ],
        "labtest_item_report": [
            # 01床 沈明远：Day 1 异常 -> Day 4 明显好转 -> Day 5 恢复正常（未来！）
            {**_k(p1), "document_id": "lab-1-d1-wbc", "test_id": "lt-1-d1", "item_code": "WBC", "item_name": "白细胞计数", "result": "14.8", "unit": "10^9/L", "abnormal_indicator": "H", "reference_range": "3.5-9.5", "report_time": "2026-04-01T11:30:00", "report_datetime": "2026-04-01T11:30:00", "report_status": "已审核"},
            {**_k(p1), "document_id": "lab-1-d4-wbc", "test_id": "lt-1-d4", "item_code": "WBC", "item_name": "白细胞计数", "result": "8.9", "unit": "10^9/L", "abnormal_indicator": "", "reference_range": "3.5-9.5", "report_time": "2026-04-04T07:50:00", "report_datetime": "2026-04-04T07:50:00", "report_status": "已审核"},
            {**_k(p1), "document_id": "lab-1-d4-crp", "test_id": "lt-1-d4", "item_code": "CRP", "item_name": "C-反应蛋白", "result": "22.4", "unit": "mg/L", "abnormal_indicator": "H", "reference_range": "0-10", "report_time": "2026-04-04T07:50:00", "report_datetime": "2026-04-04T07:50:00", "report_status": "已审核"},
            {**_k(p1), "document_id": "lab-1-d5-crp", "test_id": "lt-1-d5", "item_code": "CRP", "item_name": "C-反应蛋白", "result": "6.8", "unit": "mg/L", "abnormal_indicator": "", "reference_range": "0-10", "report_time": "2026-04-05T08:10:00", "report_datetime": "2026-04-05T08:10:00", "report_status": "已审核"},
            # 02床 周婉清：高胆红素 + CA19-9 + Day 4 复查血钾回升
            {**_k(p2), "document_id": "lab-2-d2-tbil", "test_id": "lt-2-d2", "item_code": "TBIL", "item_name": "总胆红素", "result": "186.5", "unit": "μmol/L", "abnormal_indicator": "H", "reference_range": "3.4-20.5", "report_time": "2026-04-02T16:30:00", "report_datetime": "2026-04-02T16:30:00", "report_status": "已审核"},
            {**_k(p2), "document_id": "lab-2-d3-ca199", "test_id": "lt-2-d3", "item_code": "CA199", "item_name": "糖类抗原CA19-9", "result": "412.0", "unit": "U/mL", "abnormal_indicator": "H", "reference_range": "0-37", "report_time": "2026-04-03T14:20:00", "report_datetime": "2026-04-03T14:20:00", "report_status": "已审核"},
            {**_k(p2), "document_id": "lab-2-d4-k", "test_id": "lt-2-d4", "item_code": "K", "item_name": "血清钾(K+)", "result": "3.42", "unit": "mmol/L", "abnormal_indicator": "L", "reference_range": "3.5-5.3", "report_time": "2026-04-04T08:05:00", "report_datetime": "2026-04-04T08:05:00", "report_status": "已审核"},
            # 03床 陆建国：Day 1 淀粉酶 980 -> Day 5 08:30 降至 142（Day 4 不可见，推进到 Day 5 出现！）
            {**_k(p3), "document_id": "lab-3-d1-amy", "test_id": "lt-3-d1", "item_code": "AMY", "item_name": "血清淀粉酶", "result": "980", "unit": "U/L", "abnormal_indicator": "H", "reference_range": "35-135", "report_time": "2026-04-01T17:10:00", "report_datetime": "2026-04-01T17:10:00", "report_status": "已审核"},
            {**_k(p3), "document_id": "lab-3-d5-amy", "test_id": "lt-3-pending", "item_code": "AMY", "item_name": "血清淀粉酶", "result": "142", "unit": "U/L", "abnormal_indicator": "H", "reference_range": "35-135", "report_time": "2026-04-05T08:30:00", "report_datetime": "2026-04-05T08:30:00", "report_status": "已审核"},
            # 05床 何素兰：Day 3 术前凝血正常
            {**_k(p5), "document_id": "lab-5-d3-pt", "test_id": "lt-5-d3", "item_code": "PT", "item_name": "凝血酶原时间", "result": "11.4", "unit": "s", "abnormal_indicator": "", "reference_range": "9.8-12.5", "report_time": "2026-04-03T13:00:00", "report_datetime": "2026-04-03T13:00:00", "report_status": "已审核"},
            # 06床 顾承志（未来入院 Day 5）
            {**_k(p6), "document_id": "lab-6-d5-wbc", "test_id": "lt-6-d5", "item_code": "WBC", "item_name": "白细胞计数", "result": "16.2", "unit": "10^9/L", "abnormal_indicator": "H", "reference_range": "3.5-9.5", "report_time": "2026-04-05T08:45:00", "report_datetime": "2026-04-05T08:45:00", "report_status": "已审核"},
        ],
        "exam_item_report": [
            {**_k(p1), "document_id": "ex-1-d4", "exam_id": "ex-1-d4", "exam_name": "床旁腹部超声", "exam_item_name": "床旁腹部超声", "exam_conclusion": "胆囊切除术后改变，胆囊窝及腹腔未见明显积液。", "exam_impression": "胆囊术后未见积液", "report_time": "2026-04-04T08:10:00", "report_datetime": "2026-04-04T08:10:00", "exam_result_status": "已审核"},
            {**_k(p2), "document_id": "ex-2-d3", "exam_id": "ex-2-d3", "exam_name": "上腹部增强MRI+MRCP", "exam_item_name": "上腹部增强MRI+MRCP", "exam_conclusion": "肝门部胆管壁不规则增厚伴管腔狭窄，考虑肝门部胆管癌（Bismuth IIIa型），肝内胆管明显扩张。", "exam_impression": "肝门部胆管占位（Bismuth IIIa型）", "report_time": "2026-04-03T15:10:00", "report_datetime": "2026-04-03T15:10:00", "exam_result_status": "已审核"},
            # 03床 陆建国 Day 5 上腹部增强 CT（未来！）
            {**_k(p3), "document_id": "ex-3-d5", "exam_id": "ex-3-d5", "exam_name": "上腹部增强CT", "exam_item_name": "上腹部增强CT", "exam_conclusion": "急性水肿性胰腺炎，胰周少量渗出较前吸收，未见明显坏死及脓肿形成。", "exam_impression": "急性胰腺炎渗出较前吸收", "report_time": "2026-04-05T08:40:00", "report_datetime": "2026-04-05T08:40:00", "exam_result_status": "已审核"},
        ],
        "pathology_exam_report": [
            # 02床 周婉清 Day 5 09:05 病理穿刺正式回报（Day 4 不可见，推进到 Day 5 立即出现！）
            {**_k(p2), "document_id": "path-2-d5", "pathology_id": "path-2-d5", "specimen_name": "肝门胆管刷检及活检组织", "diagnosis": "（肝门部胆管）中分化腺癌，建议结合临床及免疫组化进一步分型。", "report_time": "2026-04-05T09:05:00", "report_datetime": "2026-04-05T09:05:00", "report_status": "已审核"},
        ],
        "inpat_drug_order": [
            {**_k(p1), "order_id": "ord-1-ceft", "order_name": "注射用头孢曲松钠 2.0g ivgtt qd", "drug_name": "注射用头孢曲松钠", "order_status": "已停止", "prescribed_datetime": "2026-04-02T12:10:00", "stop_datetime": "2026-04-05T10:00:00", "prescribed_doctor": "张维明"},
            {**_k(p1), "order_id": "ord-1-dis-med", "order_name": "熊去氧胆酸胶囊 250mg po bid（出院带药）", "drug_name": "熊去氧胆酸胶囊", "order_status": "已开立", "prescribed_datetime": "2026-04-06T10:30:00", "prescribed_doctor": "张维明"},
            {**_k(p2), "order_id": "ord-2-kcl", "order_name": "10%氯化钾注射液 15ml 静脉补钾", "drug_name": "10%氯化钾注射液", "order_status": "已执行", "prescribed_datetime": "2026-04-03T21:25:00", "carried_datetime": "2026-04-03T22:00:00", "prescribed_doctor": "林思远"},
            {**_k(p3), "order_id": "ord-3-omep", "order_name": "注射用奥美拉唑钠 40mg ivgtt q12h", "drug_name": "注射用奥美拉唑钠", "order_status": "已开立", "prescribed_datetime": "2026-04-01T16:40:00", "prescribed_doctor": "林思远"},
        ],
        "inpat_nondrug_order": [
            {**_k(p1), "order_id": "nrd-1-us", "order_name": "床旁腹部超声检查", "order_status": "已完成", "prescribed_datetime": "2026-04-03T09:00:00", "carried_datetime": "2026-04-04T08:00:00"},
            {**_k(p2), "order_id": "nrd-2-mdt", "order_name": "肝胆肿瘤多学科(MDT)联合会诊申请", "order_status": "已开立", "prescribed_datetime": "2026-04-03T16:30:00"},
        ],
        "discharge_record": [
            # 01床 沈明远 Day 7 正式出院记录（Day 4/5/6 必须物理不可见！）
            {**_k(p1), "document_id": "dis-1-d7", "document_title": "出院记录", "dept_name": dept, "admission_datetime": "2026-04-01T10:00:00", "discharge_datetime": "2026-04-07T10:00:00", "record_datetime": "2026-04-07T09:40:00", "submit_datetime": "2026-04-07T09:50:00", "document_status": "已提交", "record_content": "入院诊断：胆囊结石伴急性胆囊炎。诊疗经过：入院后予抗感染并于4月2日行腹腔镜胆囊切除术，术后恢复顺利，4月5日拔除引流管，复查血常规及肝功正常，4月7日痊愈出院。出院医嘱：低脂饮食，1周后门诊复查。"},
        ],
        "rescue_record": [],
        "handover_record": [],
        "handoff_record": [],
        "transfer_in_record": [],
        "transfer_out_record": [],
        "postane_surveil_record": [],
        "mr": [],
    }


def _build_medicine_ward_tables() -> dict[str, list[dict[str, Any]]]:
    """呼吸与危重症医学科演示病区（2 例全周期合成病历，用于演示病区切换与隔离）。"""
    dept = "呼吸与危重症医学科"
    p1 = ("DEMO_P101", "DEMO_V101")
    p2 = ("DEMO_P102", "DEMO_V102")

    def _k(pair: tuple[str, str]) -> dict[str, str]:
        return {"institute_id": STD_INSTITUTE_ID, "patient_id": pair[0], "visit_id": pair[1]}

    return {
        "inpat_registration": [
            _base_case(
                patient_id=p1[0], visit_id=p1[1], name="范德明", sex="男", age=69,
                bed_no="11床", dept=dept,
                admission_dt="2026-04-02T08:00:00", discharge_dt=None,
                attending="王志强", resident="赵晓峰", chief="周明朗",
            ),
            _base_case(
                patient_id=p2[0], visit_id=p2[1], name="秦秋月", sex="女", age=56,
                bed_no="12床", dept=dept,
                admission_dt="2026-04-03T10:00:00", discharge_dt=None,
                attending="王志强", resident="赵晓峰", chief="周明朗",
            ),
        ],
        "patient_information": [
            {**_k(p1), "patient_name": "范德明", "name": "范德明", "sex": "男", "age": "69"},
            {**_k(p2), "patient_name": "秦秋月", "name": "秦秋月", "sex": "女", "age": "56"},
        ],
        "diagnosis": [
            {**_k(p1), "diagnosis_id": "dx-m1-1", "diagnosis_no": "1", "diagnosis_type": "入院诊断", "diagnosis_main": "1", "main_diag_flag": "1", "diagnosis_code": "J18.900", "diagnosis_name": "重症社区获得性肺炎伴II型呼吸衰竭", "diagnosis_time": "2026-04-02T08:30:00"},
            {**_k(p2), "diagnosis_id": "dx-m2-1", "diagnosis_no": "1", "diagnosis_type": "入院诊断", "diagnosis_main": "1", "main_diag_flag": "1", "diagnosis_code": "J45.900", "diagnosis_name": "支气管哮喘急性发作（中度）", "diagnosis_time": "2026-04-03T10:30:00"},
        ],
        "admission_record": [
            {**_k(p1), "document_id": "adm-m1", "document_title": "入院记录", "dept_name": dept, "admission_datetime": "2026-04-02T08:00:00", "record_datetime": "2026-04-02T10:00:00", "submit_datetime": "2026-04-02T10:20:00", "document_status": "已提交", "record_content": "主诉：咳嗽、咳黄脓痰伴气促5天，加重1天。血气分析提示 PaO2 54 mmHg，PaCO2 58 mmHg，胸部 CT 示双下肺大片渗出实变，予无创通气及抗感染治疗。"},
            {**_k(p2), "document_id": "adm-m2", "document_title": "入院记录", "dept_name": dept, "admission_datetime": "2026-04-03T10:00:00", "record_datetime": "2026-04-03T11:30:00", "submit_datetime": "2026-04-03T11:45:00", "document_status": "已提交", "record_content": "主诉：受凉后喘息气促2天。双肺布满呼气相哮鸣音，予布地奈德雾化及甲泼尼龙静滴平喘治疗。"},
        ],
        "first_course_record": [
            {**_k(p1), "document_id": "fc-m1", "document_title": "首次病程记录", "record_datetime": "2026-04-02T11:00:00", "submit_datetime": "2026-04-02T11:15:00", "document_status": "已提交", "record_content": "重症肺炎伴II型呼吸衰竭，予哌拉西林他唑巴坦抗感染、无创正压通气及动态血气监测。"},
        ],
        "daily_course_record": [
            {**_k(p1), "document_id": "dc-m1-d3", "document_title": "日常病程记录", "round_datetime": "2026-04-03T08:40:00", "record_datetime": "2026-04-03T09:00:00", "submit_datetime": "2026-04-03T09:10:00", "document_status": "已提交", "record_content": "无创通气耐受尚可，咳痰较前易咳出，计划明日复查动脉血气分析及降钙素原。"},
            {**_k(p2), "document_id": "dc-m2-d3", "document_title": "日常病程记录", "round_datetime": "2026-04-03T16:00:00", "record_datetime": "2026-04-03T16:20:00", "submit_datetime": "2026-04-03T16:25:00", "document_status": "已提交", "record_content": "喘息较入院缓解，双肺哮鸣音减少，计划明日复查呼气峰流速并评估减量激素。"},
        ],
        "senior_course_record": [
            {**_k(p1), "document_id": "sr-m1-d4", "document_title": "周明朗主任医师查房记录", "physician_name": "周明朗", "physician_title": "主任医师", "round_datetime": "2026-04-04T08:45:00", "record_datetime": "2026-04-04T08:55:00", "submit_datetime": "2026-04-04T09:00:00", "document_status": "已提交", "record_content": "周明朗主任医师查房指示：今晨复查动脉血气氧合明显改善，二氧化碳潴留缓解，可尝试日间间断脱机高流量氧疗，明日复查胸部 CT 评估病灶吸收。"},
        ],
        "consultation_record": [],
        "crisis_value_record": [
            {**_k(p1), "document_id": "cv-m1-d3", "document_title": "血气危急值报告", "item_name": "动脉血氧分压(PaO2)", "result": "52.0", "unit": "mmHg", "report_time": "2026-04-03T20:10:00", "record_time": "2026-04-03T20:15:00", "submit_datetime": "2026-04-03T20:20:00", "document_status": "已提交", "record_content": "血气室报告危急值：PaO2 52.0 mmHg，已立即调高无创通气参数并加强吸痰拍背。"},
        ],
        "nursing_record": [
            {**_k(p1), "document_id": "nr-m1-d4", "document_title": "护理执行记录", "record_datetime": "2026-04-04T08:15:00", "nurse_sign_datetime": "2026-04-04T08:20:00", "submit_datetime": "2026-04-04T08:20:00", "document_status": "已提交", "record_content": "08:00 测体温 37.2℃，血压 132/78mmHg，心率 88次/分，SpO2 95%。08:10 已遵医嘱静脉滴注哌拉西林他唑巴坦 4.5g 完成。"},
            {**_k(p2), "document_id": "nr-m2-d4", "document_title": "护理执行记录", "record_datetime": "2026-04-04T08:30:00", "nurse_sign_datetime": "2026-04-04T08:35:00", "submit_datetime": "2026-04-04T08:35:00", "document_status": "已提交", "record_content": "08:15 测体温 36.6℃，SpO2 98%，已遵医嘱布地奈德雾化吸入完成，喘息明显缓解。"},
        ],
        "labtest_master": [],
        "labtest_item_report": [
            {**_k(p1), "document_id": "lab-m1-d4-pao2", "test_id": "lt-m1-d4", "item_code": "PaO2", "item_name": "动脉血氧分压", "result": "74.5", "unit": "mmHg", "abnormal_indicator": "L", "reference_range": "80-100", "report_time": "2026-04-04T07:40:00", "report_datetime": "2026-04-04T07:40:00", "report_status": "已审核"},
            {**_k(p1), "document_id": "lab-m1-d5-pct", "test_id": "lt-m1-d5", "item_code": "PCT", "item_name": "降钙素原", "result": "0.32", "unit": "ng/mL", "abnormal_indicator": "", "reference_range": "0-0.5", "report_time": "2026-04-05T08:20:00", "report_datetime": "2026-04-05T08:20:00", "report_status": "已审核"},
        ],
        "exam_item_report": [
            {**_k(p1), "document_id": "ex-m1-d5", "exam_id": "ex-m1-d5", "exam_name": "胸部CT平扫复查", "exam_item_name": "胸部CT平扫复查", "exam_conclusion": "双下肺炎症实变影较前明显吸收，胸腔积液减少。", "exam_impression": "双肺炎症较前吸收", "report_time": "2026-04-05T08:50:00", "report_datetime": "2026-04-05T08:50:00", "exam_result_status": "已审核"},
        ],
        "pathology_exam_report": [],
        "surgery_record": [],
        "anesthesia_record": [],
        "postsurg_firstcourse_record": [],
        "inpat_drug_order": [
            {**_k(p1), "order_id": "ord-m1-pip", "order_name": "注射用哌拉西林钠他唑巴坦钠 4.5g ivgtt q8h", "drug_name": "哌拉西林他唑巴坦", "order_status": "已开立", "prescribed_datetime": "2026-04-02T09:00:00", "prescribed_doctor": "王志强"},
        ],
        "inpat_nondrug_order": [],
        "discharge_record": [],
        "rescue_record": [],
        "handover_record": [],
        "handoff_record": [],
        "transfer_in_record": [],
        "transfer_out_record": [],
        "postane_surveil_record": [],
        "mr": [],
    }


@lru_cache(maxsize=1)
def get_standard_demo_manifest() -> DemoPackManifest:
    return validate_demo_pack_manifest(
        {
            "contract_version": CONTRACT_VERSION,
            "pack_id": "standard-synthetic-demo-v1",
            "pack_name": "内置标准临床演示病区（高质量合成病例）",
            "source_mode": "standard",
            "deidentified": True,
            "generated_at": "2026-04-01T00:00:00+08:00",
            "wards": [
                {
                    "ward_id": WARD_SURGERY_ID,
                    "ward_name": "肝胆胰外科 · 临床演示病区",
                    "department": "肝胆胰外科",
                    "description": "覆盖术后查房、危急值与多科会诊、MDT 讨论、待回报告追踪、新入院及出院记录起草全周期。",
                    "default_demo_clock": "2026-04-04T09:30:00",
                    "min_demo_clock": "2026-04-01T14:00:00",
                    "max_demo_clock": "2026-04-07T18:00:00",
                    "timeline_milestones": [
                        {"demo_clock": "2026-04-01T18:30:00", "day_label": "第1天 · 急性入院评估", "summary": "01床胆囊炎、03床胰腺炎入院建档，初查异常"},
                        {"demo_clock": "2026-04-02T16:30:00", "day_label": "第2天 · 手术当日与新收治", "summary": "01床完成腹腔镜胆囊切除术；02床梗阻性黄疸入院"},
                        {"demo_clock": "2026-04-03T16:00:00", "day_label": "第3天 · 术后第1天与术前评估", "summary": "01床术后第1天消化科会诊；02床MRI回报；05床血管瘤入院"},
                        {"demo_clock": "2026-04-04T09:30:00", "day_label": "第4天 · 默认查房与MDT日", "summary": "4例在院：01床术后第2天新报告+上级查房；02床低钾危急值+会诊；03床检验待回；05床麻醉会诊"},
                        {"demo_clock": "2026-04-05T09:30:00", "day_label": "第5天 · 新报告回报与新入院", "summary": "02床病理正式回报；03床CT/淀粉酶回报；05床手术转术后当日；06床胆管炎新入院"},
                        {"demo_clock": "2026-04-06T11:00:00", "day_label": "第6天 · 出院准备与带药", "summary": "01床术后第4天评估出院并开立出院带药，适合体验 AI 出院记录起草"},
                        {"demo_clock": "2026-04-07T11:00:00", "day_label": "第7天 · 正式出院闭环", "summary": "01床已办理出院，完整呈现入院至出院全周期"},
                    ],
                    "cases": [
                        {"institute_id": STD_INSTITUTE_ID, "patient_id": "DEMO_P001", "visit_id": "DEMO_V001", "bed_no": "01床", "department": "肝胆胰外科", "scenario_tag": "post_op_full_lifecycle", "anchor_admission_time": "2026-04-01T10:00:00", "anchor_discharge_time": "2026-04-07T10:00:00"},
                        {"institute_id": STD_INSTITUTE_ID, "patient_id": "DEMO_P002", "visit_id": "DEMO_V002", "bed_no": "02床", "department": "肝胆胰外科", "scenario_tag": "mdt_critical_consult", "anchor_admission_time": "2026-04-02T14:00:00", "anchor_discharge_time": None},
                        {"institute_id": STD_INSTITUTE_ID, "patient_id": "DEMO_P003", "visit_id": "DEMO_V003", "bed_no": "03床", "department": "肝胆胰外科", "scenario_tag": "pending_report_tracking", "anchor_admission_time": "2026-04-01T16:00:00", "anchor_discharge_time": None},
                        {"institute_id": STD_INSTITUTE_ID, "patient_id": "DEMO_P005", "visit_id": "DEMO_V005", "bed_no": "05床", "department": "肝胆胰外科", "scenario_tag": "preop_to_postop", "anchor_admission_time": "2026-04-03T09:00:00", "anchor_discharge_time": None},
                        {"institute_id": STD_INSTITUTE_ID, "patient_id": "DEMO_P006", "visit_id": "DEMO_V006", "bed_no": "06床", "department": "肝胆胰外科", "scenario_tag": "future_admission_day5", "anchor_admission_time": "2026-04-05T08:00:00", "anchor_discharge_time": None},
                    ],
                },
                {
                    "ward_id": WARD_MEDICINE_ID,
                    "ward_name": "呼吸与危重症医学科 · 临床演示病区",
                    "department": "呼吸与危重症医学科",
                    "description": "内科危重症查房演示：血气危急值、无创通气上级查房与次日胸部 CT 吸收对比。",
                    "default_demo_clock": "2026-04-04T09:30:00",
                    "min_demo_clock": "2026-04-02T12:00:00",
                    "max_demo_clock": "2026-04-06T18:00:00",
                    "timeline_milestones": [
                        {"demo_clock": "2026-04-03T16:30:00", "day_label": "第2天 · 双例在院建档", "summary": "11床重症肺炎伴呼衰、12床哮喘急性发作"},
                        {"demo_clock": "2026-04-04T09:30:00", "day_label": "第3天 · 默认危急值与查房日", "summary": "11床昨夜低氧危急值+今晨复查血气改善+主任查房"},
                        {"demo_clock": "2026-04-05T09:30:00", "day_label": "第4天 · 复查CT与PCT回报", "summary": "11床胸部 CT 提示双肺炎症吸收，PCT 恢复正常"},
                    ],
                    "cases": [
                        {"institute_id": STD_INSTITUTE_ID, "patient_id": "DEMO_P101", "visit_id": "DEMO_V101", "bed_no": "11床", "department": "呼吸与危重症医学科", "scenario_tag": "icu_respiratory_critical", "anchor_admission_time": "2026-04-02T08:00:00", "anchor_discharge_time": None},
                        {"institute_id": STD_INSTITUTE_ID, "patient_id": "DEMO_P102", "visit_id": "DEMO_V102", "bed_no": "12床", "department": "呼吸与危重症医学科", "scenario_tag": "asthma_nebulization", "anchor_admission_time": "2026-04-03T10:00:00", "anchor_discharge_time": None},
                    ],
                },
            ],
        },
        expected_mode="standard",
    )


def get_standard_ward_tables(ward_id: str) -> dict[str, list[dict[str, Any]]]:
    if ward_id == WARD_SURGERY_ID:
        return _build_surgery_ward_tables()
    if ward_id == WARD_MEDICINE_ID:
        return _build_medicine_ward_tables()
    raise KeyError(f"unknown_standard_demo_ward:{ward_id}")
