"""Tests for syncing to the unspent singleton tip."""

from typing import Any, List, Tuple

import pytest

from chia.rpc.rpc_client import ResponseFailureError
from chia_rs.sized_bytes import bytes32
from chia.util.bech32m import encode_puzzle_hash
from click.testing import CliRunner

from cic.cli import sync_commands
from cic.cli.main import cli

from tests.cli_helpers import setup_launched_singleton, sign_unsigned_spend
from tests.cli_clients import get_node_client as mock_get_node_client
from tests.test_cli_compat_files import _pass_time


class RecordingNodeClient:
    """Wrap the mock node client and record puzzle-and-solution lookups."""

    def __init__(self, client: Any, fail_on_height_zero: bool = False, fail_method: str = ""):
        self._client = client
        self._fail_on_height_zero = fail_on_height_zero
        self._fail_method = fail_method
        self.puzzle_solution_calls: List[Tuple[bytes32, int]] = []

    async def get_puzzle_and_solution(self, coin_id: bytes32, height: int):
        self.puzzle_solution_calls.append((coin_id, height))
        if height == 0 and self._fail_on_height_zero:
            raise ResponseFailureError({"success": False, "error": "no spend found"})
        return await self._client.get_puzzle_and_solution(coin_id, height)

    async def get_coin_record_by_name(self, name: bytes32):
        if self._fail_method == "get_coin_record_by_name":
            raise RuntimeError("node request failed during sync")
        return await self._client.get_coin_record_by_name(name)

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
) -> List[RecordingNodeClient]:
    created: List[RecordingNodeClient] = []

    async def fake_get_node_client(full_node_rpc_port: Any) -> RecordingNodeClient:
        client = RecordingNodeClient(
            await mock_get_node_client(full_node_rpc_port),
            fail_on_height_zero=fail_on_height_zero,
            fail_method=fail_method,
        )
        created.append(client)
        return client

    monkeypatch.setattr(sync_commands, "get_node_client", fake_get_node_client)
    return created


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
        assert "node request failed during sync" in result.output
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
