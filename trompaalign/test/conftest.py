import pytest
from solidauth.httpclient import RateLimit

from trompaalign import extensions
from trompaalign.webserver import create_app


@pytest.fixture
def app(tmp_path):
    database_uri = f"sqlite:///{tmp_path / 'test.sqlite'}"
    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test",
            "SQLALCHEMY_DATABASE_URI": database_uri,
            "SENTRY_DSN": None,
            "BASE_URL": "http://localhost",
            "REDIS_URL": "redis://localhost:6379/15",
            "REDIRECT_URL_BACKEND": "http://localhost/api/auth/callback-backend",
            "REDIRECT_URLS": ["http://localhost", "http://localhost/api/auth/callback-backend"],
            "CLIENT_ID_DOCUMENT_URL": "http://localhost/clara.jsonld",
            "LOCAL_DEV": False,
            "RATE_LIMIT_DEFAULT": RateLimit(40, 10),
            "RATE_LIMITS": {},
            "CELERY": {
                "broker_url": "memory://",
                "result_backend": "cache+memory://",
                "task_ignore_result": True,
                "task_serializer": "json",
                "result_serializer": "json",
                "accept_content": ["json"],
                "result_accept_content": ["json"],
                "beat_schedule": {},
            },
            "CLIENT_REGISTRATION_DATA": {
                "client_name": "Clara",
                "redirect_uris": ["http://localhost", "http://localhost/api/auth/callback-backend"],
                "post_logout_redirect_uris": ["http://localhost/logout"],
                "client_uri": "http://localhost",
                "logo_uri": "http://localhost/logo.png",
                "scope": "openid webid offline_access",
                "grant_types": ["refresh_token", "authorization_code"],
                "response_types": ["code"],
                "default_max_age": 3600,
                "require_auth_time": True,
            },
        }
    )
    result = app.test_cli_runner().invoke(args=["db", "create-database"])
    assert result.exit_code == 0, result.output
    yield app
    with app.app_context():
        extensions.db.session.remove()
        extensions.db.engine.dispose()
    app.extensions["celery"].close()


@pytest.fixture
def client(app):
    return app.test_client()
