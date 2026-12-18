"""仅在构建环境从业务合同导出无数据的列投影，离线执行。"""

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT.parent / "medqc-web/backend"


def export():
    from app.services import clinical_source_contract as c
    from app.services.luxian_0609.clinical_material_policy import clinical_source_keys

    # 以真实业务函数选择投影，列名全集来自源码，别名须另行探测。
    universe = {"__future_column"}
    for p in (BACKEND / "app").rglob("*.py"):
        universe.update(re.findall(r"""['"]([a-z_][a-z_0-9]*)['"]""", p.read_text("utf-8")))
    ddl = (ROOT / "candidate_setup/clinical-rx.sql").read_text("utf8")
    specs = {}
    for name in sorted(clinical_source_keys(c.TABLES)):
        declared, selected = c.read_columns(name, universe, primary_documents_only=True)
        all_cols = "__future_column" in selected
        required = set(c.REQUIRED_COLUMNS.get(name, c.KEYS))
        if name in ("inpat_prescription", "inpat_prescription_item"):
            table = ddl.split(f"CREATE TABLE cdm.{name} (")[1].split("PRIMARY KEY")[0]
            required.update(re.findall(r"\b(\w+)\s+(?:text|timestamp\w*)\b", table))
            assert len(required) == (17 if name == "inpat_prescription" else 21)
        _, alternative = c.read_columns(
            name, universe - {"document_status"}, primary_documents_only=True
        )
        specs[name] = {
            "required": sorted(required),
            "declared": sorted(declared),
            "projection": [] if all_cols else sorted(selected | required),
            "full": all_cols,
            "alias": not all_cols and "documentstatus" in alternative - selected,
            "optional": name in c.OPTIONAL,
        }
    return {
        "version": "primary-documents-v1",
        "sources": specs,
        "excluded": sorted(set(c.TABLES) - specs.keys()),
    }


if __name__ == "__main__":

    def offline(event, args):
        if event == "socket.connect":
            raise RuntimeError("offline")

    sys.addaudithook(offline)
    sys.path.insert(0, str(BACKEND))
    payload = json.dumps(export(), sort_keys=True, indent=1) + "\n"
    Path(__file__).with_name("reader_policy.json").write_bytes(payload.encode())
