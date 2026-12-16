# DSH Linux 应用升级包操作说明（067 升至 068）

本升级包由已通过 Ubuntu 22.04 / Python 3.10 / PostgreSQL 16 断网验收的完整离线包逐字节提取，不重新编译、不携带 `wheelhouse`、Python、PostgreSQL 客户端或 `7zip`，不执行 `pip install`，不重建 `venv`，不修改 `business.env` 或 systemd 单元。

- 适用对象：已完成完整离线部署的 Ubuntu 22.04 x86_64、Python 3.10 业务服务器（当前业务库为 Alembic `20261206_000067`，拟升至 `20261215_000068`）。
- 不适用对象：从未安装依赖的新服务器（请使用完整离线安装包）。
- 样本集搬迁工具说明：旧版 `sample_set_transfer.py` 仅用于全新 062 库的 1026 样本搬迁，保留 `target_must_be_migration_062` 版本保护；**已有服务器升级不调用 `sample_set_transfer.py`，也不重新导入 1026**。
- 实际交付版本（应用 Commit、Build ID、源完整包 SHA-256、升级包 SHA-256）以随包 `BUILD.json`、`PACKAGE.json` 及同名 `.sha256` 文件为准。

---

## 0. 升级前只读预检（不停止服务，不写库）

将升级包 `MedQC-Ubuntu22-Python310-app-upgrade-<COMMIT9>.tar.gz` 与同名 `.sha256` 放入全新目录（例如 `/data/medqc/app-upgrade-068`），不要覆盖旧安装目录。

```bash
set -euo pipefail
export UPGRADE_DIR=/data/medqc/app-upgrade-068
export PKG_NAME=$(basename "$UPGRADE_DIR"/MedQC-Ubuntu22-Python310-app-upgrade-*.tar.gz)
cd "$UPGRADE_DIR"

# 1) 校验外部压缩包哈希并解压到干净目录
sha256sum -c "${PKG_NAME}.sha256"
test ! -e medqc-app-upgrade
tar --no-same-owner -xzf "$PKG_NAME"
export KIT="$UPGRADE_DIR/medqc-app-upgrade"

# 2) 校验包内全部文件哈希并核对版本身份
(cd "$KIT" && sha256sum --check --quiet SHA256SUMS)
cat "$KIT/BUILD.json" "$KIT/PACKAGE.json"

# 3) 只读检查平台、已有 venv 与 150+ 锁定依赖版本（不连库、不装包、不读 business.env）
sudo -H -u medqc-business env -C "$UPGRADE_DIR" \
  /data/medqc/business/venv/bin/python -B "$KIT/check_compat.py" --root /data/medqc/business
```

同时由管理员按现有权限**只读**核对现场运行状态与当前库版本（不改任何配置或数据）：

```bash
# 查看当前运行版本（预期为现场实测旧版 c764eeb71 / medqc-web-customer-20261211-132347）
curl --fail http://127.0.0.1:8001/api/v1/runtime-build
readlink -f /data/medqc/business/current /data/medqc/business/venv

# 只读核对当前业务库 Alembic 版本（预期为 20261206_000067）
sudo docker exec -i medqc-postgres16 psql -U postgres -d medqc_business -Atc \
  "SELECT version_num FROM public.alembic_version;"
```

检查未通过或当前库版本不是 `20261206_000067` 时立即停止并报告，不得强行跳过检查或修改锁文件。

---

## 1. 维护窗口停服、独立备份与暂存新版本

确认已获得维护窗口批准，且无正在执行的质控任务或后台 Worker。

```bash
set -euo pipefail
export ROOT=/data/medqc/business
export UPGRADE_DIR=/data/medqc/app-upgrade-068
export KIT="$UPGRADE_DIR/medqc-app-upgrade"
export OLD_APP=$(readlink -f "$ROOT/current")
export OLD_VENV=$(readlink -f "$ROOT/venv")
export NEW_BUILD=$(/data/medqc/business/venv/bin/python -c 'import json,sys;print(json.load(open(sys.argv[1]))["build_id"])' "$KIT/BUILD.json")
export NEW_APP="$ROOT/releases/$NEW_BUILD"

# 1) 停止业务前后端服务（不触碰同步服务、模型服务与 PG 容器）
sudo systemctl stop medqc-business-web.service medqc-business-api.service

# 2) 暂存新版本应用（再次核对依赖与材料存储目录，不切换 current，不写库）
sudo -H -u medqc-business env -C "$UPGRADE_DIR" \
  "$ROOT/venv/bin/python" -B "$KIT/stage_upgrade.py" \
  --root "$ROOT" --expected-current "$OLD_APP"

# 3) 核对回滚记录文件（记录 previous_current / staged_current / unchanged_venv / material_storage_dir）
cat "$ROOT/state/app-upgrade-${NEW_BUILD}.json"
```

---

## 2. 切换应用指针并执行业务库迁移（067 -> 068）

本次从 067 升至 068，新增 qc.mdt_material、qc.mdt_material_event 及索引。即使 MDT 关闭也应完成升级。先暂停提交、等待任务排空，备份并验证恢复能力。若有独立 Worker，停服和启动时一并处理，保持原配置和激活状态。

全程禁止对 `medqc_sync_*` 同步库执行任何写操作，禁止 `alembic stamp` 或 `alembic downgrade`。

```bash
set -euo pipefail
# 1) 在服务保持停止状态下，切换 current 符号链接到新版本（让迁移脚本读取新版本 alembic/versions）
sudo -u medqc-business test -f "$NEW_APP/backend/app/data/runtime_build.json"
test "$(readlink -f "$ROOT/current")" = "$OLD_APP"
test "$(readlink -f "$ROOT/venv")" = "$OLD_VENV"
sudo -u medqc-business ln -sfn "$NEW_APP" "$ROOT/current"

# 2) 使用现场已有部署工具 db-admin.py 执行全库备份（pg_dump -Fc + pg_restore --list）并升至 068
#    请将 OFFLINE_DEPLOY 替换为现场已有完整离线安装包的 deploy 目录（例如 /data/medqc/offline-install/medqc-offline/deploy）
export OFFLINE_DEPLOY=/data/medqc/offline-install/medqc-offline/deploy
sudo -H -u medqc-business env -C "$ROOT" \
  "$ROOT/venv/bin/python" -B "$OFFLINE_DEPLOY/db-admin.py" migrate --root "$ROOT"

#    记录上一步输出的备份文件路径，例如：
#    export BACKUP_DUMP=/data/medqc/business/backups/before-upgrade-YYYYMMDDTHHMMSSZ.dump

# 3) 只读校验升级后业务库结构与版本号
sudo -H -u medqc-business env -C "$ROOT" \
  "$ROOT/venv/bin/python" -B "$OFFLINE_DEPLOY/db-admin.py" check --root "$ROOT"

sudo docker exec -i medqc-postgres16 psql -U postgres -d medqc_business -Atc \
  "SELECT version_num FROM public.alembic_version;"
# 预期输出：20261215_000068
```

> 若现场已归档原始完整安装包的 `deploy/db-admin.py`，可在服务停止且 `current` 已指向 `$NEW_APP` 后，使用已有 `/data/medqc/business/tools/pg16` 执行等价命令：
> ```bash
> set -euo pipefail
> export BACKUP_DUMP="$ROOT/backups/before-upgrade-$(date -u +%Y%m%dT%H%M%SZ).dump"
> sudo -H -u medqc-business bash -c '
>   set -euo pipefail
>   set -a; source /data/medqc/business/config/business.env; set +a
>   URL="${DATABASE_URL/postgresql+psycopg2:\/\//postgresql://}"
>   /data/medqc/business/tools/pg16/pg_dump -Fc --no-password -d "$URL" -f "'"$BACKUP_DUMP"'"
>   /data/medqc/business/tools/pg16/pg_restore --list "'"$BACKUP_DUMP"'" >/dev/null
>   cd /data/medqc/business/current/backend
>   ENV=production /data/medqc/business/venv/bin/python -B -m alembic -c alembic.ini upgrade head
>   ENV=production /data/medqc/business/venv/bin/python -B -c "from app.database.connection import engine; from app.core.server_startup import validate_server_schema; validate_server_schema(engine); print(\"schema_ok\")"
> '
> ```

---

## 3. 启动服务与只读验收

```bash
set -euo pipefail
sudo systemctl start medqc-business-api.service
curl --fail http://127.0.0.1:8001/api/v1/runtime-build
sudo systemctl start medqc-business-web.service
curl --fail http://127.0.0.1/api/v1/runtime-build
curl --fail http://127.0.0.1/workstation-v5/login >/dev/null
sudo systemctl status medqc-business-api.service medqc-business-web.service --no-pager
test "$(readlink -f "$ROOT/venv")" = "$OLD_VENV"
```

验收要点：
1. `/api/v1/runtime-build` 返回的 `git_commit` 与 `build_id` 与本包 `BUILD.json`、`frontend/dist/build-info.json` 完全一致。
2. 使用现有账号只读登录，核对账号角色权限不变、本院病历池/首页统计/完整分析/联审详情正常，既有 1026 历史结果仍可读。
3. 不在验收阶段点击模型测试、不重跑客户病历、不修改同步或模型服务配置。

---

## 4. 失败恢复与回滚（严格区分“应用回滚”与“数据库恢复”）

从 `$ROOT/state/app-upgrade-${NEW_BUILD}.json` 读取 `previous_current`（记为 `OLD_APP`）和 `unchanged_venv`（记为 `OLD_VENV`），严禁猜测路径，严禁执行 `alembic downgrade` 或删除新 release 目录。

### 场景 A：尚未执行数据库迁移（业务库仍停留在 `20261206_000067`）—— 仅回切应用

```bash
set -euo pipefail
sudo systemctl stop medqc-business-web.service medqc-business-api.service
case "$OLD_APP" in /data/medqc/business/releases/*) ;; *) exit 1;; esac
case "$OLD_VENV" in /data/medqc/business/venvs/*) ;; *) exit 1;; esac
test "$(readlink -f /data/medqc/business/venv)" = "$OLD_VENV"
sudo -u medqc-business test -d "$OLD_APP"
sudo -u medqc-business ln -sfn "$OLD_APP" /data/medqc/business/current
sudo systemctl start medqc-business-api.service medqc-business-web.service
curl --fail http://127.0.0.1:8001/api/v1/runtime-build
```

### 场景 B：已执行迁移或数据库状态未知

保持暂停提交，停止相关服务并核实库版本。旧版 c764eeb71 不接受 068，不能仅回切应用。由数据库管理员确认无新增业务数据丢失风险，保全当前库并在隔离环境验证升级前备份可恢复。经现场批准恢复到 067 后，核对版本及业务数据，再按场景 A 回切旧应用。无法确认时保持停服并排查，不自动覆盖现库。

## 验收边界

- 本升级包在 GitHub Actions 独立 Ubuntu 22.04 / Python 3.10 / PostgreSQL 16 断网环境中完成完整包验证（空库迁移到 068、独立 062 样本搬迁与版本保护、独立 065 -> 066 -> 067 -> 068 升级及备份恢复演练）与精简应用升级包依赖复用/暂存/回切验证。
- 全程仅使用隔离合成数据，未连接医院服务器或同步 CDM，未调用真实模型，未重跑客户病历。医院现场依赖、systemd、浏览器页面与业务验收由 DSH 另行确认。
