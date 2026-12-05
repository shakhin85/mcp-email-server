from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial

import aioimaplib
import pytest
from loguru import logger

from mcp_email_server.adapters.metadata import ClassicMetadataProvider
from mcp_email_server.adapters.mutations import ClassicMutationProvider
from mcp_email_server.adapters.reads import ClassicReadProvider
from mcp_email_server.application import metadata as metadata_application
from mcp_email_server.application import mutations as mutations_application
from mcp_email_server.application import reads as reads_application
from mcp_email_server.application.limits import APPLICATION_LIMITS
from mcp_email_server.application.metadata import (
    ListEmailMetadataQuery,
    MetadataAccountSnapshot,
    MetadataProviderError,
)
from mcp_email_server.application.mutations import (
    MutationAccountSnapshot,
    MutationProviderError,
    SetEmailFlagsCommand,
)
from mcp_email_server.application.reads import (
    DownloadAttachmentCommand,
    GetEmailContentQuery,
    ListMailboxesQuery,
    ReadAccountSnapshot,
    ReadProviderError,
)
from mcp_email_server.config import EmailServer, EmailSettings
from mcp_email_server.emails.classic import ClassicEmailHandler

PASSWORD = "PASSWORD_SENTINEL"  # noqa: S105
USER_NAME = "private-user@example.test"
MAILBOX = "PrivateMailbox"
PROVIDER_TEXT = "PROVIDER_TEXT_SENTINEL"
COMMAND_TIMEOUT_SECONDS = 0.3


async def _metadata(handler: ClassicEmailHandler) -> object:
    return await ClassicMetadataProvider(handler).mailbox_state(MAILBOX)


async def _mutation(handler: ClassicEmailHandler) -> object:
    return await ClassicMutationProvider(handler).set_flags(
        SetEmailFlagsCommand("work", ("1",), "add", (r"\Seen",), MAILBOX),
        MutationAccountSnapshot("work", "managed", (), (), False),
    )


async def _mailboxes(handler: ClassicEmailHandler) -> object:
    return await ClassicReadProvider(handler).list_mailboxes(ListMailboxesQuery("work"))


def _read_account() -> ReadAccountSnapshot:
    return ReadAccountSnapshot(account_name="work", mode="managed", allowed_senders=(), enable_attachment_download=True)


async def _attachment(handler: ClassicEmailHandler) -> object:
    return await ClassicReadProvider(handler).fetch_attachment(
        DownloadAttachmentCommand(
            account_name="work",
            email_id="1",
            attachment_name="private.pdf",
            save_path="/private/private.pdf",
            mailbox=MAILBOX,
        ),
        _read_account(),
    )


ProviderCall = Callable[[ClassicEmailHandler], Awaitable[object]]
PROVIDER_CALLS = [
    pytest.param(_metadata, "STATUS", "metadata", MetadataProviderError, id="metadata"),
    pytest.param(_mutation, "SELECT", "mutation", MutationProviderError, id="mutation"),
    pytest.param(_mailboxes, "LIST", "list_mailboxes", ReadProviderError, id="mailboxes"),
    pytest.param(_attachment, "SELECT", "fetch_attachment", ReadProviderError, id="attachment"),
]


@asynccontextmanager
async def _imap_server(failing_command: str, failure: str) -> AsyncIterator[int]:
    writers: list[asyncio.StreamWriter] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writers.append(writer)
        writer.write(b"* OK ready\r\n")
        while line := await reader.readline():
            tag, command = line.decode().split()[:2]
            if command == failing_command:
                if failure == "hang":
                    continue
                if failure == "drop":
                    break
                writer.write(f"{tag} NO {PROVIDER_TEXT}\r\n".encode())
                continue
            if command == "CAPABILITY":
                writer.write(b"* CAPABILITY IMAP4rev1\r\n")
            writer.write(f"{tag} OK done\r\n".encode())
            if command == "LOGOUT":
                break
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        for writer in writers:
            writer.close()


def _handler(port: int, command_timeout_seconds: float = COMMAND_TIMEOUT_SECONDS) -> ClassicEmailHandler:
    incoming = EmailServer(user_name=USER_NAME, password=PASSWORD, host="127.0.0.1", port=port, use_ssl=False)
    handler = ClassicEmailHandler(
        EmailSettings(account_name="work", full_name="Private Name", email_address=USER_NAME, incoming=incoming)
    )
    handler.incoming_client.imap_class = partial(aioimaplib.IMAP4, timeout=command_timeout_seconds)
    return handler


@pytest.fixture
def failure_records() -> Iterator[list[str]]:
    records: list[str] = []
    sink_id = logger.add(
        lambda message: records.append(str(message)),
        format="{level}:{message}",
        level="WARNING",
        filter=lambda record: record["message"].startswith("Provider failure"),
    )
    yield records
    logger.remove(sink_id)


def _only_record(records: list[str]) -> str:
    assert len(records) == 1
    for private_value in (PASSWORD, USER_NAME, MAILBOX, PROVIDER_TEXT, "private.pdf", "127.0.0.1"):
        assert private_value not in records[0]
    return records[0]


@pytest.mark.parametrize(("call", "command", "operation", "error_type"), PROVIDER_CALLS)
async def test_command_timeout_is_logged_with_its_stage(
    call: ProviderCall, command: str, operation: str, error_type: type[Exception], failure_records: list[str]
) -> None:
    async with _imap_server(command, "hang") as port:
        with pytest.raises(error_type, match="provider_failure"):
            await call(_handler(port))

    record = _only_record(failure_records)
    assert f"operation={operation} error=TimeoutError stage={command.lower()} connection_lost=False" in record
    assert float(record.rsplit("elapsed_seconds=", 1)[1]) >= COMMAND_TIMEOUT_SECONDS


@pytest.mark.parametrize(("call", "command", "operation", "error_type"), PROVIDER_CALLS)
async def test_dropped_connection_is_distinguished_from_timeout(
    call: ProviderCall, command: str, operation: str, error_type: type[Exception], failure_records: list[str]
) -> None:
    async with _imap_server(command, "drop") as port:
        with pytest.raises(error_type, match="provider_failure"):
            await call(_handler(port))

    record = _only_record(failure_records)
    assert f"operation={operation} " in record
    assert f"stage={command.lower()} connection_lost=True" in record


@pytest.mark.parametrize(("call", "command", "operation", "error_type"), PROVIDER_CALLS)
async def test_refused_connection_is_logged_as_connect_stage(
    call: ProviderCall, command: str, operation: str, error_type: type[Exception], failure_records: list[str]
) -> None:
    async with _imap_server(command, "hang") as port:
        pass

    with pytest.raises(error_type, match="provider_failure"):
        await call(_handler(port))

    record = _only_record(failure_records)
    assert f"operation={operation} error=ConnectionRefusedError stage=connect" in record


@pytest.mark.parametrize(("call", "command", "operation", "error_type"), PROVIDER_CALLS)
async def test_rejected_login_is_logged_without_credentials_or_provider_text(
    call: ProviderCall, command: str, operation: str, error_type: type[Exception], failure_records: list[str]
) -> None:
    async with _imap_server("LOGIN", "reject") as port:
        with pytest.raises(error_type, match="provider_failure"):
            await call(_handler(port))

    record = _only_record(failure_records)
    assert f"operation={operation} error=ImapAuthenticationError stage=login connection_lost=False" in record


async def test_content_failure_hidden_in_failed_ids_is_logged(failure_records: list[str]) -> None:
    async with _imap_server("SELECT", "hang") as port:
        response = await ClassicReadProvider(_handler(port)).get_content(
            GetEmailContentQuery(account_name="work", email_ids=("1",), mailbox=MAILBOX), _read_account()
        )

    assert response.failed_ids == ["1"]
    assert "operation=get_content error=TimeoutError stage=select" in _only_record(failure_records)


async def test_search_timeout_is_not_a_lost_connection(failure_records: list[str]) -> None:
    async with _imap_server("UID", "hang") as port:
        with pytest.raises(MetadataProviderError, match="provider_failure"):
            await ClassicMetadataProvider(_handler(port)).list_metadata(
                ListEmailMetadataQuery(account_name="work", mailbox=MAILBOX, subject="Договор"),
                MetadataAccountSnapshot(account_name="work", mode="managed", allowed_senders=()),
            )

    record = _only_record(failure_records)
    assert "Договор" not in record
    assert "operation=metadata error=TimeoutError stage=search connection_lost=False" in record


async def test_successful_call_logs_no_failure(failure_records: list[str]) -> None:
    async with _imap_server("NOOP", "hang") as port:
        assert await _mailboxes(_handler(port)) == []

    assert failure_records == []


APPLICATION_TIMEOUT_SECONDS = 0.2
SLOW_COMMAND_TIMEOUT_SECONDS = 2.0
APPLICATION_DEADLINES = [
    pytest.param(
        metadata_application,
        metadata_application._bounded_provider_call,
        _metadata,
        "STATUS",
        "metadata",
        MetadataProviderError,
        id="metadata",
    ),
    pytest.param(
        mutations_application,
        mutations_application._bounded_provider_effect,
        _mutation,
        "SELECT",
        "mutation",
        TimeoutError,
        id="mutation",
    ),
    pytest.param(
        reads_application,
        reads_application._bounded_provider_call,
        _mailboxes,
        "LIST",
        "list_mailboxes",
        ReadProviderError,
        id="reads",
    ),
]
ApplicationDeadline = Callable[[Awaitable[object]], Awaitable[object]]


@pytest.mark.parametrize(("module", "deadline", "call", "command", "operation", "error_type"), APPLICATION_DEADLINES)
async def test_application_deadline_is_logged_with_its_stage(
    monkeypatch: pytest.MonkeyPatch,
    module: object,
    deadline: ApplicationDeadline,
    call: ProviderCall,
    command: str,
    operation: str,
    error_type: type[Exception],
    failure_records: list[str],
) -> None:
    limits = replace(APPLICATION_LIMITS, provider_timeout_seconds=APPLICATION_TIMEOUT_SECONDS)
    monkeypatch.setattr(module, "APPLICATION_LIMITS", limits)
    async with _imap_server(command, "hang") as port:
        with pytest.raises(error_type):
            await deadline(call(_handler(port, SLOW_COMMAND_TIMEOUT_SECONDS)))

    record = _only_record(failure_records)
    assert f"operation={operation} error=TimeoutError stage={command.lower()} connection_lost=False" in record
    assert float(record.rsplit("elapsed_seconds=", 1)[1]) >= APPLICATION_TIMEOUT_SECONDS


async def test_client_cancellation_is_not_logged_as_provider_failure(failure_records: list[str]) -> None:
    async with _imap_server("STATUS", "hang") as port:
        request = asyncio.create_task(
            metadata_application._bounded_provider_call(_metadata(_handler(port, SLOW_COMMAND_TIMEOUT_SECONDS)))
        )
        await asyncio.sleep(APPLICATION_TIMEOUT_SECONDS)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

    assert failure_records == []
