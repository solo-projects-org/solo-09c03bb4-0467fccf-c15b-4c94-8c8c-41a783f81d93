# -*- coding: utf-8 -*-
"""Flask 应用工厂。"""

from __future__ import annotations

import os

from flask import Flask

from . import db


def create_app(db_path: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-secret-change-me")
    app.config["DB_PATH"] = db_path or os.environ.get(
        "ARCHIVE_DB_PATH", "/data/archive.db"
    )

    directory = os.path.dirname(os.path.abspath(app.config["DB_PATH"]))
    os.makedirs(directory, exist_ok=True)

    # 注意：sqlite3 连接的上下文管理器只管理事务、不会关闭连接，
    # 必须显式 close，否则多进程（gunicorn 多 worker）下建库可能不刷盘。
    conn = db.get_db(app.config["DB_PATH"])
    try:
        db.init_db(conn)
    finally:
        conn.close()

    from .routes import bp
    app.register_blueprint(bp)

    @app.template_filter("yesno")
    def yesno(value: bool) -> str:
        return "是" if value else "否"

    @app.template_filter("pct")
    def pct(value: float) -> str:
        """概率转百分比文本，保留四位小数（如 0.0950 -> 9.5000%）。"""
        return f"{float(value) * 100:.4f}%"

    return app
