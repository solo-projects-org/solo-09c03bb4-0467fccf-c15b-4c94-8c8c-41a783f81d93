# -*- coding: utf-8 -*-
"""网页路由：底册更正上传、版本浏览、抽检方案试算/采用、抽卷核验。"""

from __future__ import annotations

from contextlib import contextmanager

from flask import (Blueprint, abort, current_app, flash, redirect,
                   render_template, request, url_for)

from . import db, sampling

bp = Blueprint("main", __name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024  # 10 MiB


@contextmanager
def _conn():
    """请求级 SQLite 连接：正常退出提交、异常回滚，并确保连接关闭。

    sqlite3 自带的上下文管理器只管事务、不关闭连接；这里显式 close，
    避免 gunicorn 多 worker 下连接悬空导致写盘不可见。
    """
    conn = db.get_db(current_app.config["DB_PATH"])
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _read_upload(field_name: str) -> tuple[bytes, str]:
    """读取上传文件，返回 (原始字节, 文件名)。"""
    upload = request.files.get(field_name)
    if upload is None or upload.filename == "":
        raise ValueError("请选择要上传的 CSV 文件")
    raw = upload.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise ValueError("上传文件超过 10 MiB 上限")
    return raw, upload.filename


@bp.route("/")
def index():
    with _conn() as conn:
        versions = db.list_versions(conn)
        verifications = db.list_verifications(conn)
        plans = db.list_plans(conn)
    return render_template("index.html",
                           versions=versions,
                           verifications=verifications,
                           plans=plans)


@bp.route("/upload", methods=["POST"])
def upload_registry():
    """上传卷号 CSV 更正整册：校验通过才生成新版本，失败不影响旧版。"""
    try:
        raw, filename = _read_upload("registry_file")
        volumes = sampling.parse_volume_csv(raw)
        if not volumes:
            raise ValueError("CSV 中没有解析到任何卷号，请检查文件内容")
        duplicates = sampling.find_duplicates(volumes)
        if duplicates:
            shown = "、".join(duplicates[:20])
            more = " ……" if len(duplicates) > 20 else ""
            raise ValueError(f"底册存在重号 {len(duplicates)} 个，已拒绝更正：{shown}{more}")
        with _conn() as conn:
            digest = db.content_hash(volumes)
            same = conn.execute(
                "SELECT id FROM registry_versions WHERE content_sha256 = ? "
                "ORDER BY id DESC LIMIT 1",
                (digest,),
            ).fetchone()
            version_id = db.insert_version(conn, volumes, filename)
        if same is not None:
            flash(f"已保存为第 {version_id} 版；内容与第 {same['id']} 版完全相同。",
                  "info")
        else:
            flash(f"底册更正成功，已保存为第 {version_id} 版（共 {len(volumes)} 个卷号）。",
                  "success")
    except UnicodeDecodeError:
        flash("文件不是有效的 UTF-8 编码 CSV，请另存为 UTF-8 后再上传。", "error")
    except ValueError as exc:
        flash(str(exc), "error")
    except Exception as exc:  # 入库失败等：旧版保持可用
        current_app.logger.exception("registry upload failed")
        flash(f"更正失败，未生成新版本（旧版底册仍可核验）：{exc}", "error")
    return redirect(url_for("main.index"))


@bp.route("/versions/<int:version_id>")
def version_detail(version_id: int):
    with _conn() as conn:
        version = db.get_version(conn, version_id)
        if version is None:
            flash(f"第 {version_id} 版不存在", "error")
            return redirect(url_for("main.index"))
        volumes = db.get_volumes(conn, version_id)
        plans = db.list_plans(conn, version_id=version_id)
    return render_template("version_detail.html",
                           version=version, volumes=volumes, plans=plans,
                           max_registry_size=sampling.MAX_REGISTRY_SIZE)


def _parse_plan_form(registry_size: int) -> sampling.SamplingPlan:
    """从当前请求表单解析试算参数并求最小方案，任何错误抛 ValueError。"""
    # 合格档允许为 0（底册零缺页）。
    try:
        d0 = int(request.form.get("d0", "").strip())
    except ValueError as exc:
        raise ValueError("合格档整册缺页卷数必须是整数") from exc
    if d0 < 0 or d0 > registry_size:
        raise ValueError(f"合格档整册缺页卷数必须在 0 到 {registry_size} 之间")

    d1 = sampling.parse_positive_int(
        request.form.get("d1", ""), "不合格档整册缺页卷数",
        upper=registry_size,
    )
    if d1 <= d0:
        raise ValueError("不合格档缺页卷数必须高于合格档")

    alpha_limit = sampling.parse_probability(
        request.form.get("alpha_limit", ""), "误拒概率上限"
    )
    beta_limit = sampling.parse_probability(
        request.form.get("beta_limit", ""), "误收概率上限"
    )
    return sampling.find_min_plan(
        registry_size, d0, d1, alpha_limit, beta_limit
    )


@bp.route("/versions/<int:version_id>/plan", methods=["GET", "POST"])
def plan_trial(version_id: int):
    """底册详情页的抽检方案试算入口：可反复改上限试算，采用前不留任何记录。"""
    with _conn() as conn:
        version = db.get_version(conn, version_id)
        if version is None:
            flash(f"第 {version_id} 版不存在", "error")
            return redirect(url_for("main.index"))
        registry_size = version["volume_count"]

    if registry_size > sampling.MAX_REGISTRY_SIZE:
        flash(f"第 {version_id} 版共 {registry_size} 卷，试算仅支持不超过 "
              f"{sampling.MAX_REGISTRY_SIZE} 卷的底册。", "error")
        return redirect(url_for("main.version_detail", version_id=version_id))

    form = {}
    plan = None
    if request.method == "POST":
        form = {
            "d0": request.form.get("d0", "").strip(),
            "d1": request.form.get("d1", "").strip(),
            "alpha_limit": request.form.get("alpha_limit", "").strip(),
            "beta_limit": request.form.get("beta_limit", "").strip(),
        }
        try:
            plan = _parse_plan_form(registry_size)
        except ValueError as exc:
            flash(str(exc), "error")

    return render_template(
        "plan.html",
        version=version,
        form=form,
        plan=plan,
        max_registry_size=sampling.MAX_REGISTRY_SIZE,
    )


@bp.route("/versions/<int:version_id>/plan/adopt", methods=["POST"])
def adopt_plan(version_id: int):
    """采用当前表单参数对应的最小方案，快照入库后直接进入清单核验。"""
    with _conn() as conn:
        version = db.get_version(conn, version_id)
        if version is None:
            flash(f"第 {version_id} 版不存在", "error")
            return redirect(url_for("main.index"))
        registry_size = version["volume_count"]

        if registry_size > sampling.MAX_REGISTRY_SIZE:
            flash(f"第 {version_id} 版共 {registry_size} 卷，超出试算支持范围。",
                  "error")
            return redirect(url_for("main.version_detail",
                                    version_id=version_id))
        try:
            plan = _parse_plan_form(registry_size)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("main.plan_trial", version_id=version_id))

        plan_id = db.insert_plan(conn, version_id=version_id,
                                 plan_dict=plan.to_dict())

    flash(f"已采用方案（编号 #{plan_id}）：名额 {plan.n} 卷、容许缺页 "
          f"{plan.c} 卷；核验只认第 {version_id} 版底册与该名额。", "success")
    return redirect(url_for("main.verify", plan_id=plan_id))


def _load_adopted_plan(conn, plan_id_raw: str):
    """解析并加载已采用方案；任何异常返回 (None, 错误响应)。"""
    versions = db.list_versions(conn)
    try:
        plan_id = int((plan_id_raw or "").strip())
    except (TypeError, ValueError):
        flash("请先在底册详情页试算并采用抽检方案，再进入核验。", "error")
        return None, (render_template("verify.html", versions=versions,
                                      plan=None), 400)
    plan_row = db.get_plan(conn, plan_id)
    if plan_row is None:
        flash(f"方案 #{plan_id} 不存在或尚未采用，无法核验。", "error")
        return None, (render_template("verify.html", versions=versions,
                                      plan=None), 400)
    return plan_row, None


@bp.route("/verify", methods=["GET", "POST"])
def verify():
    with _conn() as conn:
        versions = db.list_versions(conn)

        # ---- 方案绑定：核验只认已采用方案指定的底册与名额 --------------
        plan_row, error_response = _load_adopted_plan(
            conn, request.values.get("plan_id", "")
        )
        if error_response is not None:
            return error_response
        plan_version = db.get_version(conn, plan_row["version_id"])
        if plan_version is None:
            abort(500)

        if request.method == "GET":
            return render_template("verify.html", versions=versions,
                                   plan=plan_row)

        # ---- 表单参数校验 --------------------------------------------------
        try:
            version_id = int(request.form.get("version_id", "").strip())
        except (TypeError, ValueError):
            flash("请选择有效的底册版号", "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400

        try:
            seed = int(request.form.get("seed", "").strip())
        except (TypeError, ValueError):
            flash("种子必须是整数（允许负数）", "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400

        try:
            quota_raw = request.form.get("quota", "").strip()
            quota = int(quota_raw)
            if quota <= 0:
                raise ValueError
        except (TypeError, ValueError):
            flash("名额必须是正整数", "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400

        # ---- 错版 / 错名额：直接退回，不生成核验记录 ----------------------
        if version_id != plan_row["version_id"]:
            flash(f"退回：方案 #{plan_row['id']} 只认第 "
                  f"{plan_row['version_id']} 版底册，与所选第 {version_id} "
                  f"版不符；本次未生成核验记录。", "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400
        if quota != plan_row["sample_size"]:
            flash(f"退回：方案 #{plan_row['id']} 的名额为 "
                  f"{plan_row['sample_size']} 卷，与所填 {quota} 卷不符；"
                  f"本次未生成核验记录。", "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400

        try:
            raw, filename = _read_upload("sample_file")
        except ValueError as exc:
            flash(str(exc), "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400

        try:
            uploaded = sampling.parse_volume_csv(raw)
        except UnicodeDecodeError:
            flash("文件不是有效的 UTF-8 编码 CSV，请另存为 UTF-8 后再上传。",
                  "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400

        if not uploaded:
            flash("上传清单中没有解析到任何卷号", "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400

        # ---- 核验开始：只使用此刻已生效的各版底册（快照语义） --------------
        effective_ids = db.effective_version_ids(conn)
        if version_id not in effective_ids:
            flash(f"第 {version_id} 版底册不存在或尚未生效，无法核验", "error")
            return render_template("verify.html", versions=versions,
                                   plan=plan_row), 400

        selected_volumes = db.get_volumes(conn, version_id)
        result = sampling.verify(selected_volumes, uploaded, seed, quota,
                                 version_id=version_id)

        # 指定版对不上时，列出所有能按原顺序抽出这份清单的其他旧版。
        matching: list[dict] = []
        if not result.passed:
            candidates = [
                (vid, db.get_volumes(conn, vid))
                for vid in effective_ids
                if vid != version_id
            ]
            matching = sampling.find_matching_versions(
                candidates, uploaded, seed, quota
            )

        verification_id = db.insert_verification(
            conn,
            selected_version_id=version_id,
            plan_id=plan_row["id"],
            seed=seed,
            quota=quota,
            filename=filename,
            uploaded_count=len(uploaded),
            passed=result.passed,
            duplicates=result.duplicates,
            missing=result.missing,
            extra=result.extra,
            order_ok=result.order_ok,
            matching_versions=matching,
            result_dict=result.to_dict(),
        )

    return render_template("result.html",
                           r=result,
                           matching=matching,
                           filename=filename,
                           verification_id=verification_id,
                           plan=plan_row)
