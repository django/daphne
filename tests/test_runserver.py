import logging

import pytest
from django.core.management.color import color_style
from django.utils.log import ServerFormatter

from daphne.management.commands.runserver import Command


@pytest.mark.parametrize(
    ("status", "expected_level"),
    [
        (101, logging.INFO),
        (200, logging.INFO),
        (304, logging.INFO),
        (302, logging.INFO),
        (404, logging.WARNING),
        (400, logging.WARNING),
        (500, logging.ERROR),
    ],
)
def test_log_action_http_emits_no_ansi_and_sets_status_code(
    caplog, status, expected_level
):
    command = Command()
    command.style = color_style(force_color=True)
    details = {
        "method": "GET",
        "path": "/example/",
        "status": status,
        "time_taken": 0.01,
        "client": "127.0.0.1:8000",
    }

    with caplog.at_level(logging.INFO, logger="django.channels.server"):
        command.log_action("http", "complete", details)

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == expected_level
    assert record.status_code == status
    assert "\x1b[" not in record.getMessage()
    assert record.getMessage() == f"HTTP GET /example/ {status} [0.01, 127.0.0.1:8000]"


def test_log_action_works_with_django_server_formatter(caplog):
    command = Command()
    details = {
        "method": "GET",
        "path": "/",
        "status": 200,
        "time_taken": 0.02,
        "client": "127.0.0.1:8000",
    }

    with caplog.at_level(logging.INFO, logger="django.channels.server"):
        command.log_action("http", "complete", details)

    formatter = ServerFormatter("[{server_time}] {message}", style="{")
    formatter.style = color_style(force_color=True)
    formatted = formatter.format(caplog.records[0])
    assert "HTTP GET / 200 [0.02, 127.0.0.1:8000]" in formatted
    assert "\x1b[" in formatted
