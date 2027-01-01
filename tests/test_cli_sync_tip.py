"""Tests for syncing to the unspent singleton tip."""

import asyncio

from pathlib import Path
from typing import Any, List, Optional, Tuple

import pytest

from chia.rpc.rpc_client import ResponseFailureError
from chia_rs.sized_bytes import bytes32
from chia.util.bech32m import encode_puzzle_hash
from click.testing import CliRunner

from cic.cli import sync_commands
from cic.cli.common import open_sync_store
from cic.cli.main import cli
from cic.cli.record_types import SingletonRecord

from tests.cli_helpers import setup_launched_singleton, sign_unsigned_spend
from tests.cli_clients import get_node_client as mock_get_node_client
from tests.test_cli_compat_files import _pass_time


class RecordingNodeClient:
    """Wrap the mock node client and record puzzle-and-solution lookups."""

    def __init__(
        self,
        client: Any,
        fail_on_height_zero: bool = False,
        fail_method: str = "",
        fail_with: Optional[Exception] = None,
        same_block_coin_id: Optional[bytes32] = None,
    ):
        self._client = client
        self._fail_on_height_zero = fail_on_height_zero
        self._fail_method = fail_method
        self._fail_with = fail_with
        self._same_block_coin_id = same_block_coin_id
        self.puzzle_solution_calls: List[Tuple[bytes32, int]] = []

    async def get_puzzle_and_solution(self, coin_id: bytes32, height: int):
        self.puzzle_solution_calls.append((coin_id, height))
        if height == 0 and self._fail_on_height_zero:
            raise ResponseFailureError({"success": False, "error": "no spend found"})
        return await self._client.get_puzzle_and_solution(coin_id, height)

    async def get_coin_record_by_name(self, name: bytes32):
        if self._fail_with is not None:
            raise self._fail_with
        if self._fail_method == "get_coin_record_by_name":
            raise RuntimeError("node request failed during sync")
        record = await self._client.get_coin_record_by_name(name)
        if record is not None and name == self._same_block_coin_id:
            assert record.spent_block_index > 0
            record = record.replace(confirmed_block_index=record.spent_block_index)
        return record

    def close(self):
        self._client.close()

    async def await_closed(self):
        await self._client.await_closed()

    def __getattr__(self, name: str):
        return getattr(self._client, name)


def _patch_node_client(
    monkeypatch: pytest.MonkeyPatch,
    fail_on_height_zero: bool = False,
    fail_method: str = "",
    fail_with: Optional[Exception] = None,
    same_block_coin_id: Optional[bytes32] = None,
) -> List[RecordingNodeClient]:
    created: List[RecordingNodeClient] = []

    async def fake_get_node_client(full_node_rpc_port: Any) -> RecordingNodeClient:
        client = RecordingNodeClient(
            await mock_get_node_client(full_node_rpc_port),
            fail_on_height_zero=fail_on_height_zero,
            fail_method=fail_method,
            fail_with=fail_with,
            same_block_coin_id=same_block_coin_id,
        )
        created.append(client)
        return client

    monkeypatch.setattr(sync_commands, "get_node_client", fake_get_node_client)
    return created


def _latest_singleton(sync_db_path: Path) -> Optional[SingletonRecord]:
    async def read() -> Optional[SingletonRecord]:
        async with open_sync_store(str(sync_db_path)) as sync_store:
            return await sync_store.get_latest_singleton()

    return asyncio.run(read())


def test_sync_does_not_request_puzzle_and_solution_for_unspent_tip(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        launched = setup_launched_singleton(runner)
        clients = _patch_node_client(monkeypatch, fail_on_height_zero=True)

        result = runner.invoke(cli, ["sync", "--db-path", str(launched.sync_db_path)])

        assert result.exit_code == 0, result.output
        assert len(clients) == 1
        assert all(height != 0 for _, height in clients[0].puzzle_solution_calls)


def test_sync_failure_exits_nonzero_and_prints_error(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        launched = setup_launched_singleton(runner)
        _patch_node_client(monkeypatch, fail_method="get_coin_record_by_name")

        result = runner.invoke(cli, ["sync", "--db-path", str(launched.sync_db_path), "--show"])

        assert result.exit_code != 0
        assert "RuntimeError: node request failed during sync" in result.output
        assert "Current time:" not in result.output


def test_sync_reads_spent_singleton_and_reaches_unspent_tip(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        launched = setup_launched_singleton(runner)
        filename = "payment.txt"
        result = runner.invoke(
            cli,
            [
                "payment",
                "--filename",
                filename,
                "--db-path",
                str(launched.sync_db_path),
                "--pubkeys",
                ",".join(launched.pubkey_files[0:3]),
                "--amount",
                "0",
                "--recipient-address",
                encode_puzzle_hash(bytes32([0] * 32), "xch"),
            ],
        )
        assert result.exit_code == 0, result.output
        spend_bundle = sign_unsigned_spend(filename, [0, 1, 2])
        _pass_time(int(launched.prefarm_info.withdrawal_timelock))
        result = runner.invoke(cli, ["push_tx", "--spend-bundle", bytes(spend_bundle).hex()])
        assert result.exit_code == 0, result.output
        assert r"{'success': True, 'status': 'SUCCESS'}" in result.output

        clients = _patch_node_client(monkeypatch, fail_on_height_zero=True)
        result = runner.invoke(cli, ["sync", "--db-path", str(launched.sync_db_path)])

        assert result.exit_code == 0, result.output
        assert len(clients) == 1
        heights = [height for _, height in clients[0].puzzle_solution_calls]
        assert any(height > 0 for height in heights)
        assert all(height != 0 for height in heights)


def test_sync_timeout_error_with_empty_message(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        launched = setup_launched_singleton(runner)
        _patch_node_client(monkeypatch, fail_with=TimeoutError())

        result = runner.invoke(cli, ["sync", "--db-path", str(launched.sync_db_path)])

        assert result.exit_code == 1
        assert "TimeoutError" in result.output


def test_sync_reads_singleton_spent_in_same_block(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = CliRunner()
    with runner.isolated_filesystem():
        launched = setup_launched_singleton(runner)
        recipient = encode_puzzle_hash(bytes32([0] * 32), "xch")

        result = runner.invoke(
            cli,
            [
                "payment",
                "--filename",
                "first.txt",
                "--db-path",
                str(launched.sync_db_path),
                "--pubkeys",
                ",".join(launched.pubkey_files[0:3]),
                "--amount",
                "0",
                "--recipient-address",
                recipient,
            ],
        )
        assert result.exit_code == 0, result.output
        first_bundle = sign_unsigned_spend("first.txt", [0, 1, 2])
        _pass_time(int(launched.prefarm_info.withdrawal_timelock))
        result = runner.invoke(cli, ["push_tx", "--spend-bundle", bytes(first_bundle).hex()])
        assert result.exit_code == 0, result.output
        assert r"{'success': True, 'status': 'SUCCESS'}" in result.output

        result = runner.invoke(cli, ["sync", "--db-path", str(launched.sync_db_path)])
        assert result.exit_code == 0, result.output
        target_singleton = _latest_singleton(launched.sync_db_path)
        assert target_singleton is not None
        target_coin_id = target_singleton.coin.name()

        result = runner.invoke(
            cli,
            [
                "payment",
                "--filename",
                "second.txt",
                "--db-path",
                str(launched.sync_db_path),
                "--pubkeys",
                ",".join(launched.pubkey_files[0:3]),
                "--amount",
                "0",
                "--recipient-address",
                recipient,
            ],
        )
        assert result.exit_code == 0, result.output
        second_bundle = sign_unsigned_spend("second.txt", [0, 1, 2])
        _pass_time(int(launched.prefarm_info.withdrawal_timelock))
        result = runner.invoke(cli, ["push_tx", "--spend-bundle", bytes(second_bundle).hex()])
        assert result.exit_code == 0, result.output
        assert r"{'success': True, 'status': 'SUCCESS'}" in result.output

        clients = _patch_node_client(monkeypatch, same_block_coin_id=target_coin_id)
        result = runner.invoke(cli, ["sync", "--db-path", str(launched.sync_db_path)])

        assert result.exit_code == 0, result.output
        assert len(clients) == 1
        target_calls = [
            (coin_id, height) for coin_id, height in clients[0].puzzle_solution_calls if coin_id == target_coin_id
        ]
        assert len(target_calls) == 1
        assert target_calls[0][1] > 0

        latest_singleton = _latest_singleton(launched.sync_db_path)
        assert latest_singleton is not None
        assert latest_singleton.coin.parent_coin_info == target_coin_id
        assert latest_singleton.coin.name() != target_coin_id
