"""纯合成病例。时间均为北京时间，日序从 4 月 1 日开始。"""

CASES = [
    (
        "肺部感染",
        "发热伴咳黄痰三天",
        "痰涂片已送，开始抗感染",
        "夜间热峰下降，仍有湿啰音",
        "咳痰减少，评估抗菌药调整",
        "CRP",
        "C反应蛋白",
        "mg/L",
        [112, 69, 32, 15],
    ),
    (
        "胆囊结石",
        "进食油腻后右上腹痛",
        "禁食，完成术前评估",
        "腹腔镜术后切口疼痛，观察渗血",
        "排气后耐受流食，鼓励下床",
        "WBC",
        "白细胞",
        "10^9/L",
        [10, 12, 8, 7],
    ),
    (
        "结肠恶性肿瘤",
        "便血伴乏力两周，外院活检提示腺癌",
        "申请病理复核和分期检查",
        "影像已回，等待病理复核",
        "组织多学科讨论，评估手术耐受",
        "HB",
        "血红蛋白",
        "g/L",
        [94, 92, 94, 96],
    ),
    (
        "低钾血症",
        "腹泻后双下肢乏力",
        "关注血钾，持续心电监护",
        "肌力改善，监测出入量",
        "腹泻停止，复评电解质",
        "K",
        "血钾",
        "mmol/L",
        [2.4, 3.4, 3.8, 4.1],
    ),
    (
        "慢性肾病",
        "双下肢水肿一周",
        "记录尿量，申请肾内科会诊",
        "水肿减轻，复评容量负荷",
        "体重下降，继续记录液体平衡",
        "Cr",
        "肌酐",
        "μmol/L",
        [212, 204, 196, 188],
    ),
    (
        "慢阻肺急性加重",
        "活动后喘息加重",
        "低流量吸氧，评估呼吸功",
        "喘息减轻，仍需观察血气",
        "试行床边活动，评估耐量",
        "PCO2",
        "二氧化碳分压",
        "mmHg",
        [55, 51, 48, 46],
    ),
    (
        "消化道出血",
        "黑便两次伴头晕",
        "监测循环及便色，备内镜",
        "未再解黑便，观察贫血",
        "进流食无腹痛，评估活动风险",
        "HB",
        "血红蛋白",
        "g/L",
        [90, 86, 89, 92],
    ),
    (
        "尿路感染",
        "尿频尿痛两日",
        "留取中段尿培养",
        "尿痛缓解，等待药敏",
        "依据培养复评用药",
        "WBC",
        "白细胞",
        "10^9/L",
        [15, 12, 9, 7],
    ),
    (
        "心力衰竭",
        "夜间阵发性呼吸困难",
        "半卧位，监测体重",
        "可短时平卧，记录尿量",
        "踝部水肿改善，复评心功能",
        "BNP",
        "脑钠肽",
        "pg/mL",
        [980, 810, 608, 480],
    ),
    (
        "缺铁性贫血",
        "劳累后心悸",
        "评估铁储备和慢性失血",
        "活动耐量稳定，完善病因检查",
        "口服补铁耐受，安排随访",
        "HB",
        "血红蛋白",
        "g/L",
        [96, 95, 97, 98],
    ),
    (
        "急性胰腺炎",
        "上腹痛向背部放射",
        "评估疼痛及容量状态",
        "腹痛减轻，评估肠内营养",
        "无呕吐，逐步恢复进食",
        "AMY",
        "淀粉酶",
        "U/L",
        [580, 340, 146, 90],
    ),
    (
        "糖尿病",
        "多饮多尿伴血糖波动",
        "监测餐前血糖",
        "调整饮食，记录夜间血糖",
        "完成自我监测宣教，拟出院",
        "GLU",
        "空腹血糖",
        "mmol/L",
        [12, 9, 7, 6],
    ),
    (
        "急性肝损伤",
        "纳差伴尿色加深",
        "核对用药史，复查肝功能",
        "食欲改善，观察黄疸",
        "转氨酶下降，继续随访",
        "ALT",
        "丙氨酸转氨酶",
        "U/L",
        [320, 238, 164, 92],
    ),
    (
        "血小板减少",
        "皮肤瘀点逐渐增多",
        "评估黏膜出血风险",
        "无新发出血，复查血象",
        "瘀点消退，观察血小板趋势",
        "PLT",
        "血小板",
        "10^9/L",
        [42, 54, 78, 101],
    ),
    (
        "社区获得性肺炎",
        "发热伴胸痛一天",
        "新入院，完善胸部影像",
        "体温下降，观察氧合",
        "胸痛缓解，评估活动耐量",
        "CRP",
        "C反应蛋白",
        "mg/L",
        [83, 55, 24, 12],
    ),
    (
        "急性胃肠炎",
        "恶心呕吐伴口干",
        "评估脱水，记录出入量",
        "饮水后无呕吐，试半流食",
        "进食恢复，准备出院",
        "Na",
        "血钠",
        "mmol/L",
        [131, 135, 138, 139],
    ),
]


def at(day, hour, minute=0):
    return f"2026-04-{day:02}T{hour:02}:{minute:02}:00"


def synthetic():
    for i, (dx, symptom, first, second, third, code, name, unit, trend) in enumerate(
        CASES, 1
    ):
        start = 1 if i <= 14 else i - 13
        end = start + (3 if i in (10, 12) else 4)
        events = []

        def emit(table, time, text="", delay=None, **fields):
            visible = delay or time
            data = dict(record_datetime=time, available_at=visible, **fields)
            if text:
                data.update(
                    record_content=text,
                    submit_datetime=visible,
                    document_status="SIGNED",
                )
            if table == "surgery_record":
                data.update(surgery_name="腹腔镜胆囊切除术")
            if table == "anesthesia_record":
                data.update(anesthesia_method="气管插管全麻", anesthesia_end_time=time)
            if table == "inpat_drug_order":
                data.update(drug_name=data["order_name"])
            if table == "consultation_record":
                data.update(consultation_time=time)
            if table == "crisis_value_record":
                data.update(item_name="血钾", result="2.4", unit="mmol/L")
            events.append(
                dict(table=table, data=data, document_id=f"DEMO_{i}_{len(events)}")
            )

        def order(key, title, time, drug=False):
            emit(
                "inpat_drug_order" if drug else "inpat_nondrug_order",
                time,
                prescribed_datetime=time,
                order_id=key,
                order_name=title,
                order_content=title,
                order_status="已开立",
            )

        emit(
            "admission_record",
            at(start, 4),
            f"主诉：{symptom}。初步诊断：{dx}。{first}。",
        )
        emit("first_course_record", at(start, 5), f"{dx}。{symptom}。计划：{first}。")
        for j in range(end - start):
            d = start + j
            note = [first, second, third, "复查后病情平稳，整理出院计划"][j]
            plan = f"明日复查{name}。" if d + 1 < end else "拟明日出院，交代复诊事项。"
            key = f"DEMO_L{i}_{j}"
            order(key, name, at(d, 5, 5))
            emit(
                "labtest_master",
                at(d, 5, 20),
                test_id=key,
                order_id=key,
                apply_datetime=at(d, 5, 5),
                sample_datetime=at(d, 5, 20),
                test_name=name,
            )
            emit(
                "labtest_item_report",
                at(d, 6),
                delay=at(d, 6, 5),
                test_id=key,
                order_id=key,
                item_name=name,
                item_code=code,
                result=str(trend[j]),
                unit=unit,
                specimen="全血"
                if code in ("HB", "PLT", "WBC")
                else "动脉血"
                if code == "PCO2"
                else "血清",
                report_time=at(d, 6),
            )
            emit(
                "senior_course_record",
                at(d, 15),
                f"查房：{note}。{plan}",
                round_datetime=at(d, 15),
                document_title="主治医师查房记录",
            )
            emit(
                "daily_course_record",
                at(d, 16),
                f"{dx}，{name}{trend[j]} {unit}。{note}。{plan}",
                delay=at(d, 16, 20),
                document_title="日常病程记录",
            )
            emit(
                "nursing_record",
                at(d, 18),
                f"床旁交接：{note}。{plan}",
                document_title="护理记录",
            )
        if i in (1, 8, 15):
            order(f"DEMO_AB{i}", "头孢曲松注射液", at(start, 9), True)
        if i in (1, 8):
            key = f"DEMO_C{i}"
            sample = "痰" if i == 1 else "中段尿"
            order(key, sample + "培养", at(1, 7))
            emit(
                "labtest_master",
                at(1, 8),
                apply_datetime=at(1, 7),
                test_id=key,
                order_id=key,
                test_name=sample + "培养",
            )
            emit(
                "labtest_item_report",
                at(3, 10),
                report_time=at(3, 10),
                test_id=key,
                order_id=key,
                item_name=sample + "培养",
                specimen=sample,
                result="肺炎链球菌" if i == 1 else "大肠埃希菌",
            )
        if i in (1, 3, 15):
            key = f"DEMO_E{i}"
            order(key, "胸部CT", at(start, 9))
            emit(
                "exam_master",
                at(start, 9),
                apply_datetime=at(start, 9),
                exam_id=key,
                order_id=key,
            )
            emit(
                "exam_item_report",
                at(start + 1, 8),
                delay=at(start + 1, 10),
                report_time=at(start + 1, 8),
                exam_id=key,
                exam_item_id=key,
                order_id=key,
                exam_item_name="胸部CT",
                exam_conclusion="未见明确占位" if i == 3 else "右下肺斑片状实变",
            )
        if i == 2:
            order("DEMO_OP", "腹腔镜胆囊切除术", at(1, 17))
            for table, text, hour in [
                ("anesthesia_record", "气管插管全麻，苏醒后拔管", 11),
                ("surgery_record", "腹腔镜胆囊切除，术毕止血满意", 12),
                ("postsurg_firstcourse_record", "术后清醒，观察引流及切口", 13),
            ]:
                emit(
                    table,
                    at(2, hour),
                    text,
                    surgery_begin_time=at(2, 9),
                    surgery_end_time=at(2, 11),
                    surgery_id="DEMO_OP",
                    order_id="DEMO_OP",
                )
        if i == 3:
            order("DEMO_P", "病理切片复核", at(1, 10))
            emit(
                "pathology_exam_master",
                at(1, 10),
                apply_datetime=at(1, 10),
                order_id="DEMO_P",
                pathology_id="DEMO_P",
            )
            emit(
                "pathology_exam_report",
                at(3, 9),
                report_time=at(3, 9),
                order_id="DEMO_P",
                pathology_id="DEMO_P",
                pathology_diagnosis="结肠中分化腺癌",
            )
            emit(
                "consultation_record",
                at(3, 14),
                "MDT讨论：外科、肿瘤科及营养科共同评估，先改善营养后复评手术时机。",
            )
        if i == 4:
            emit(
                "crisis_value_record",
                at(1, 6, 6),
                "血钾2.4 mmol/L，电话通知病区。",
                test_id="DEMO_L4_0",
                report_time=at(1, 6, 6),
            )
            order("DEMO_K", "补钾及复查血钾", at(1, 6, 15))
            emit(
                "daily_course_record",
                at(1, 10),
                "危急值已接报，监护下补钾，复查血钾3.1 mmol/L，继续监测。",
            )
            emit(
                "labtest_master",
                at(1, 9),
                apply_datetime=at(1, 6, 15),
                test_id="DEMO_K",
                order_id="DEMO_K",
                test_name="血钾",
            )
            emit(
                "labtest_item_report",
                at(1, 9, 45),
                report_time=at(1, 9, 45),
                test_id="DEMO_K",
                order_id="DEMO_K",
                item_name="血钾",
                item_code="K",
                result="3.1",
                unit="mmol/L",
                specimen="血清",
            )
        if i == 5:
            order("DEMO_CON", "肾内科会诊", at(1, 9))
            emit(
                "consultation_record",
                at(2, 10),
                "肾内科意见：严格记录24小时尿量，监测肌酐。",
                order_id="DEMO_CON",
            )
            emit(
                "daily_course_record",
                at(2, 12),
                "已按肾内科会诊意见执行出入量记录，并安排复查肌酐。",
                order_id="DEMO_CON",
            )
        if i in (4, 6, 7):
            emit(
                "handover_record",
                at(1, 19),
                f"重点交班：{dx}，{first}，异常立即报告。",
                shift_time=at(1, 19),
            )
        emit(
            "discharge_record",
            at(end, 10),
            f"因{symptom}入院。{dx}，经治疗好转，门诊复查{name}。",
            discharge_datetime=at(end, 10),
        )
        yield dict(
            number=i, admission=at(start, 3), discharge=at(end, 10), events=events
        )
