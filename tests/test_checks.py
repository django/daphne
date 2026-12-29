import django
import pytest
from django.conf import settings
from django.contrib.staticfiles.handlers import StaticFilesHandler
from django.test import RequestFactory
from django.test.utils import override_settings

from daphne.checks import check_daphne_installed
from daphne.management.commands.runserver import Command


@pytest.fixture(scope="module", autouse=True)
def configure_django():
    settings.configure(
        INSTALLED_APPS=["daphne.apps.DaphneConfig", "django.contrib.staticfiles"]
    )
    django.setup()


def test_check_daphne_installed():
    errors = check_daphne_installed(None)
    assert len(errors) == 0
    with override_settings(INSTALLED_APPS=["django.contrib.staticfiles", "daphne"]):
        errors = check_daphne_installed(None)
        assert len(errors) == 1
        assert errors[0].id == "daphne.E001"


@pytest.mark.parametrize(
    ("debug", "flags", "serve_static"),
    [
        (True, [], True),
        (True, ["--nostatic"], False),
        (False, [], False),
        (False, ["--insecure"], True),
    ],
)
def test_noasgi_staticfiles(debug, flags, serve_static):
    with override_settings(DEBUG=debug, STATIC_URL="/static/"):
        command = Command()
        parser = command.create_parser("manage.py", "runserver")
        options = vars(parser.parse_args(["--noasgi", *flags]))
        assert (
            isinstance(command.get_handler(**options), StaticFilesHandler)
            is serve_static
        )


@pytest.mark.parametrize(("debug", "flags"), [(True, []), (False, ["--insecure"])])
def test_noasgi_serves_static_file(tmp_path, debug, flags):
    content = b"static file contents"
    (tmp_path / "sample.txt").write_bytes(content)
    with override_settings(
        DEBUG=debug, STATIC_URL="/static/", STATICFILES_DIRS=[tmp_path]
    ):
        command = Command()
        parser = command.create_parser("manage.py", "runserver")
        options = vars(parser.parse_args(["--noasgi", *flags]))
        handler = command.get_handler(**options)
        request = RequestFactory().get("/static/sample.txt")
        statuses = []

        def start_response(status, headers):
            statuses.append(status)

        response = handler(request.environ, start_response)
        try:
            assert statuses == ["200 OK"]
            assert b"".join(response) == content
        finally:
            response.close()


@override_settings(INSTALLED_APPS=["daphne.apps.DaphneConfig"], DEBUG=True)
def test_noasgi_without_staticfiles():
    command = Command()
    parser = command.create_parser("manage.py", "runserver")
    options = vars(parser.parse_args(["--noasgi"]))
    assert not isinstance(command.get_handler(**options), StaticFilesHandler)
