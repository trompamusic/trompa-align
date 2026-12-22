import logging
import math
from logging.config import dictConfig
from urllib.parse import urlsplit

import flask
import sentry_sdk
from celery import Celery, Task
from celery.result import AsyncResult
from flask import current_app, jsonify, redirect, request, url_for
from sentry_sdk.integrations.celery import CeleryIntegration
from sentry_sdk.integrations.flask import FlaskIntegration
from solidauth import client, httpclient
from solidauth.solid import ProviderConfigurationError, lookup_provider_from_profile
from werkzeug.exceptions import NotFound

from trompaalign import api_auth, cli, cli_api, extensions, tasks
from trompaalign.solid import (
    SolidError,
    get_storage_from_profile,
    upload_midi_to_pod,
    upload_webmidi_to_pod,
)

logger = logging.getLogger(__name__)

# The built clara frontend, copied here by the production Dockerfile stage
CLARA_BUILD_DIRECTORY = "/clara"


def celery_init_app(app: flask.Flask) -> Celery:
    class FlaskTask(Task):
        def __call__(self, *args: object, **kwargs: object) -> object:
            with app.app_context():
                return self.run(*args, **kwargs)

    celery_app = Celery(app.name, task_cls=FlaskTask)
    celery_app.config_from_object(app.config["CELERY"])
    celery_app.autodiscover_tasks(["trompaalign"], force=True)
    celery_app.set_default()
    app.extensions["celery"] = celery_app
    return celery_app


def configure_logging():
    print("Configuring logging")
    dictConfig(
        {
            "version": 1,
            "formatters": {
                "default": {
                    "format": "[%(asctime)s] %(levelname)s in %(module)s: %(message)s",
                }
            },
            "handlers": {
                "wsgi": {
                    "class": "logging.StreamHandler",
                    "stream": "ext://flask.logging.wsgi_errors_stream",
                    "formatter": "default",
                },
                "console": {
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stdout",
                    "formatter": "default",
                },
            },
            "root": {"level": "INFO", "handlers": ["wsgi"]},
            "loggers": {
                "trompaalign": {"level": "DEBUG", "handlers": ["console"], "propagate": False},
            },
        }
    )


def create_app(config=None):
    configure_logging()
    app = flask.Flask(__name__, static_folder=f"{CLARA_BUILD_DIRECTORY}/static")
    if config is None:
        app.config.from_pyfile("../config.py")
    else:
        app.config.from_mapping(config)
    httpclient.set_user_agent(f"CLARA/1.0 (+{app.config['BASE_URL']})")
    httpclient.reset_rate_limits()
    rate = app.config["RATE_LIMIT_DEFAULT"]
    httpclient.set_default_rate_limit(rate.limit, rate.period)
    for host, rate in app.config["RATE_LIMITS"].items():
        try:
            httpclient.set_rate_limit(host, rate.limit, rate.period)
        except ValueError as exc:
            raise ValueError(f"Invalid TR_ALIGN_RATE_LIMITS: {host!r}: {exc}") from exc
    extensions.db.init_app(app)
    extensions.backend.init_app(app)
    extensions.cors.init_app(app)
    api_auth.init_app(app)

    if app.config["SENTRY_DSN"]:
        sentry_sdk.init(
            dsn=app.config["SENTRY_DSN"],
            integrations=[
                FlaskIntegration(),
                CeleryIntegration(),
            ],
            traces_sample_rate=1.0,
        )

    celery_init_app(app)
    app.register_blueprint(webserver_bp)

    app.cli.add_command(cli.cli)
    app.cli.add_command(cli.db_bp)
    app.cli.add_command(cli_api.cli_api)
    return app


webserver_bp = flask.Blueprint("trompaalign", __name__)


def local_redirect_path(value: str | None) -> str | None:
    """Return value if it is a path on this site (e.g. "/select?score=..."), otherwise None.

    Refuses "//host", any backslash (browsers read "/\\host" as "//host"), and control characters,
    which browsers strip (a tab in "/<tab>/host" also leaves "//host").
    """
    if not isinstance(value, str) or not value.startswith("/") or value.startswith("//"):
        return None
    if "\\" in value or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return None
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return None
    return value


@webserver_bp.route("/clara.jsonld")
def clara_jsonld():
    # In Solid-OIDC you can register a client by having the "client_id" field be a URL to a json-ld document
    # It's normally recommended that this is a static file, but for simplicity serve it from flask

    baseurl = current_app.config["BASE_URL"]
    if not baseurl.endswith("/"):
        baseurl += "/"

    client_information = {
        "@context": ["https://www.w3.org/ns/solid/oidc-context.jsonld"],
        "client_id": baseurl + "clara.jsonld",
        **current_app.config["CLIENT_REGISTRATION_DATA"],
    }

    response = jsonify(client_information)
    response.content_type = "application/ld+json"
    return response


@webserver_bp.route("/clara-backend.jsonld")
@webserver_bp.route("/clara-backend<string:suffix>.jsonld")
def clara_backend_jsonld(suffix=""):
    # In Solid-OIDC you can register a client by having the "client_id" field be a URL to a json-ld document
    # It's normally recommended that this is a static file, but for simplicity serve it from flask

    baseurl = current_app.config["BASE_URL"]
    baseurl = baseurl.removesuffix("/")

    client_information = {
        "@context": ["https://www.w3.org/ns/solid/oidc-context.jsonld"],
        "client_id": baseurl + url_for("trompaalign.clara_backend_jsonld", suffix=suffix),
        **current_app.config["CLIENT_REGISTRATION_DATA"],
    }

    response = jsonify(client_information)
    response.content_type = "application/ld+json"
    return response


@webserver_bp.route("/api/auth/request", methods=["POST"])
def auth_request():
    webid = request.form.get("webid_or_provider")
    redirect_after = request.form.get("redirect_after")

    redirect_url = flask.current_app.config["REDIRECT_URL_BACKEND"]
    cl = client.SolidClient(
        extensions.backend.backend, client_id_document_url=current_app.config["CLIENT_ID_DOCUMENT_URL"]
    )

    registration_request = current_app.config["CLIENT_REGISTRATION_DATA"]
    try:
        data = cl.generate_authentication_url(webid, registration_request, redirect_url)

        provider = data["provider"]
        flask.session["provider"] = provider
        flask.session["redirect_after"] = redirect_after
        log_messages = data.get("log_messages", [])
        print("AUTH LOG")
        for log_message in log_messages:
            print(" ", log_message)

        return jsonify(data)

    except (client.NoProviderError, ProviderConfigurationError) as e:
        return jsonify({"error": str(e)}), 400


@webserver_bp.route("/api/auth/callback-backend", methods=["GET"])
def auth_callback_backend():
    auth_code = flask.request.args.get("code")
    state = flask.request.args.get("state")

    provider = flask.request.args.get("iss")
    if not provider and "provider" in flask.session:
        provider = flask.session["provider"]
    if not provider:
        logger.warning("Backend login callback without a provider in the session or arguments")
        return "No provider found", 400

    redirect_url = flask.current_app.config["REDIRECT_URL_BACKEND"]
    client_id_document_url = current_app.config["CLIENT_ID_DOCUMENT_URL"]
    cl = client.SolidClient(extensions.backend.backend, client_id_document_url=client_id_document_url)
    try:
        success, data = cl.authentication_callback(auth_code, state, provider, redirect_url)
    except (client.BadClientIdError, ProviderConfigurationError) as e:
        return jsonify({"error": str(e)}), 400

    # On success `data` holds the user's access and refresh tokens, so never log it whole
    if success:
        logger.info("Backend login with %r succeeded", provider)
    else:
        error = data.get("error") if isinstance(data, dict) else None
        logger.warning("Backend login with %r failed: %r", provider, error)

    redirect_after = flask.session.get("redirect_after")

    if success:
        # redirect_after comes from the client, so only follow it within Clara
        return redirect(local_redirect_path(redirect_after) or "/")
    else:
        return "Error when doing callback", 500


@webserver_bp.route("/api/check_user_perms")
@api_auth.require_signed_request
def check_user_perms():
    """Check whether the backend has a valid access token for the caller."""
    profile_url = flask.g.webid

    provider = lookup_provider_from_profile(profile_url)
    cl = client.SolidClient(
        extensions.backend.backend, client_id_document_url=current_app.config["CLIENT_ID_DOCUMENT_URL"]
    )
    try:
        # Get an access token, and if it exists then also check that it hasn't expired.
        # if it expired, try and refresh it and return an error if that fails.
        client_id = cl.client_id_document_url
        if client_id is None:
            client_id = cl.get_client_id_and_secret_for_provider(provider)[0]
        cl.get_valid_access_token(provider, profile_url)
        has_permission = True
    except (client.NoSuchAuthenticationError, client.BadClientIdError):
        has_permission = False
    except client.TokenRefreshRateLimited as exc:
        headers = {} if exc.retry_after is None else {"Retry-After": str(math.ceil(exc.retry_after))}
        return jsonify({"error": "token_refresh_rate_limited"}), 503, headers
    except client.TokenRefreshFailed:
        has_permission = False
        # Token refresh failed, so we should delete the authentication and force the user to re-authenticate.
        extensions.backend.backend.delete_token_response(provider, profile_url, client_id)

    return jsonify({"has_permission": has_permission})


@webserver_bp.route("/api/add/status")
@api_auth.require_signed_request
def add_score_status():
    task_id = request.args.get("task")
    if not task_id:
        return jsonify({"status": "error", "message": "Missing `task` parameter"}), 400

    result = AsyncResult(task_id)
    if result.failed():
        if isinstance(result.result, SolidError):
            # This is a known failure mode, one of our custom exceptions
            return jsonify({"status": "error", "error": str(result.result)})
        else:
            # An unknown failure mode
            print("Unknown failure mode", result.result)
            print(result.traceback)
            sentry_sdk.capture_exception(result.result)
            return jsonify({"status": "unknown", "error": str(result.result)})
    else:
        if result.ready():
            # Finished
            return jsonify({"status": "ok", "container": result.result})
        else:
            # Still running
            return jsonify({"status": "pending"})


@webserver_bp.route("/api/add", methods=["POST"])
@api_auth.require_signed_request
def add_score():
    body = request.get_json()
    if not isinstance(body, dict):
        return jsonify({"status": "error", "message": "Request body must be a JSON object"}), 400
    if set(body) != {"score"}:
        return jsonify({"status": "error", "message": "Expected only the `score` field"}), 400

    score_url = body["score"]
    if not isinstance(score_url, str):
        return jsonify({"status": "error", "message": "`score` must be a string"}), 400

    if not score_url:
        return jsonify({"status": "error", "message": "Missing `score` parameter"}), 400

    task = tasks.add_score.delay(flask.g.webid, score_url)
    return jsonify({"status": "queued", "task_id": task.task_id})


@webserver_bp.route("/api/align", methods=["POST"])
@api_auth.require_signed_request
def align():
    file = request.files.get("file")
    if file is None:
        return jsonify({"status": "error", "message": "Missing `file` parameter"}), 400

    payload = file.read()
    midi_type = request.form.get("midi_type")
    score_url = request.form.get("score")
    profile = flask.g.webid
    label = request.form.get("label")

    provider = lookup_provider_from_profile(profile)
    storage = get_storage_from_profile(profile)
    cl = client.SolidClient(
        extensions.backend.backend, client_id_document_url=current_app.config["CLIENT_ID_DOCUMENT_URL"]
    )

    print("Uploading file")
    if midi_type == "webmidi":
        webmidi_url = upload_webmidi_to_pod(cl, provider, profile, storage, payload)
        midi_url = None
    elif midi_type == "midi":
        midi_url = upload_midi_to_pod(cl, provider, profile, storage, payload)
        webmidi_url = None
    else:
        return jsonify({"status": "error", "message": "Must have midi_type of webmidi or midi"}), 400
    if not label:
        return jsonify({"status": "error", "message": "Missing `label` parameter"}), 400

    task = tasks.align_recording.delay(profile, score_url, webmidi_url, midi_url, label)
    print("made task", task.task_id)
    return jsonify({"status": "queued", "task_id": task.task_id})


@webserver_bp.route("/api/align/status")
@api_auth.require_signed_request
def align_status():
    task_id = request.args.get("task")
    if not task_id:
        return jsonify({"status": "error", "message": "Missing `task` parameter"}), 400

    result = AsyncResult(task_id)
    if result.failed():
        if isinstance(result.result, SolidError):
            # This is a known failure mode, one of our custom exceptions
            return jsonify({"status": "error", "error": str(result.result)})
        if isinstance(result.result, tasks.AlignmentFailed):
            return jsonify({"status": "error", "error": str(result.result), "midi_url": result.result.midi_url})
        else:
            # An unknown failure mode
            print("Unknown failure mode", result.result)
            print(result.traceback)
            sentry_sdk.capture_exception(result.result)
            return jsonify({"status": "unknown", "error": str(result.result)})
    else:
        if result.ready():
            # Finished
            payload = result.result
            response = {"status": "ok"}
            if payload is None:
                return jsonify(response)
            if isinstance(payload, dict):
                response.update(payload)
                return jsonify(response)
            logger.error(
                "Unexpected payload type returned from align_recording task: %s",
                type(payload),
            )
            return jsonify(response)
        else:
            # Still running
            return jsonify({"status": "pending"})


@webserver_bp.route("/", defaults={"path": "index.html"})
@webserver_bp.route("/<path:path>")
def catch_all(path):
    # send_from_directory refuses paths that resolve outside the directory (e.g. "..%2F"),
    # so anything that isn't a file in the clara build gets the app's index.html
    try:
        return flask.send_from_directory(CLARA_BUILD_DIRECTORY, path)
    except NotFound:
        return flask.send_from_directory(CLARA_BUILD_DIRECTORY, "index.html")
