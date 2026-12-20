"""Flask application factory and entrypoint for EventSync - Live Workshop Check-In."""

from __future__ import annotations

import logging
import os

from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from flask_wtf.csrf import CSRFError

from config import CONFIG_MAP
from extensions import bcrypt, csrf, db
from routes.api_routes import api_bp
from routes.auth_routes import auth_bp
from routes.main_routes import main_bp
from services.auth import current_user


def create_app(config_name: str | None = None, config_overrides: dict | None = None) -> Flask:
    """Create and configure a Flask application instance."""
    load_dotenv()

    env_name = config_name or os.environ.get("FLASK_ENV", "development")
    config_cls = CONFIG_MAP.get(env_name, CONFIG_MAP["development"])

    app = Flask(__name__)
    app.config.from_object(config_cls)
    if config_overrides:
        app.config.update(config_overrides)

    # Configure safe structured logging without exposing secrets
    log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    db.init_app(app)
    bcrypt.init_app(app)
    csrf.init_app(app)

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(api_bp)

    @app.context_processor
    def inject_globals():
        return {
            "app_title": app.config["APP_TITLE"],
            "current_user": current_user(),
        }

    def _wants_json() -> bool:
        return request.path.startswith("/api/")

    @app.errorhandler(CSRFError)
    def handle_csrf_error(err):
        if _wants_json():
            return jsonify({"error": "CSRF validation failed.", "code": "csrf_failed"}), 400
        return render_template("errors/400.html", message="Security token expired or missing (CSRF). Please refresh and try again."), 400

    @app.errorhandler(400)
    def bad_request(_err):
        if _wants_json():
            return jsonify({"error": "Bad request."}), 400
        return render_template("errors/400.html", message="Invalid request parameters."), 400

    @app.errorhandler(403)
    def forbidden(_err):
        if _wants_json():
            return jsonify({"error": "Permission denied.", "code": "forbidden"}), 403
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(_err):
        if _wants_json():
            return jsonify({"error": "Resource not found."}), 404
        return render_template("errors/404.html"), 404

    @app.errorhandler(409)
    def conflict(_err):
        if _wants_json():
            return jsonify({"error": "Conflict with current resource state."}), 409
        return render_template("errors/409.html"), 409

    @app.errorhandler(500)
    def server_error(err):
        app.logger.exception("Unhandled server error: %s", type(err).__name__)
        if _wants_json():
            return jsonify({"error": "An unexpected internal error occurred."}), 500
        return render_template("errors/500.html"), 500

    return app


app = create_app()

if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    host = os.environ.get("FLASK_RUN_HOST", "127.0.0.1")
    port = int(os.environ.get("FLASK_RUN_PORT", "5000"))
    app.run(host=host, port=port, debug=app.config.get("DEBUG", False), threaded=True)
