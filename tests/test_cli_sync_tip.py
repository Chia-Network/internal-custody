"""Tests for syncing to the unspent singleton tip."""

import asyncio

from pathlib import Path
from typing import Any, List, Optional, Tuple

import pytest

from chia._tests.util.spend_sim import SimClient, SpendSim
from chia.rpc.rpc_client import ResponseFailureError
from chia.types.blockchain_format.coin import Coin
from chia_rs.sized_bytes import bytes32
from chia.util.bech32m import encode_puzzle_hash
from click.testing import CliRunner

from cic.cli import sync_commands
from cic.cli.common import open_sync_store
from cic.cli.main import cli
from cic.cli.record_types import SingletonRecord
from cic.drivers.singleton import construct_p2_singleton

from tests.cli_helpers import setup_launched_singleton, sign_unsigned_spend
from tests.cli_clients import get_node_client as mock_get_node_client
from tests.series_helpers import create_p2_singleton_coins
from tests.test_cli_compat_files import _pass_time


class RecordingNodeClient:
    """Wrap the mock node client and record calls made through it."""

    def __init__(
        self,
        client: Any,
        fail_on_height_zero: bool = False,
        fail_method: str = "",
        fail_with: Optional[Exception] = None,
        same_block_coin_id: Optional[bytes32] = None,
        fail_puzzle_hash: Optional[bytes32] = None,
    ):
        self._client = client
        self._fail_on_height_zero = fail_on_height_zero
        self._fail_method = fail_method
        self._fail_with = fail_with
        self._same_block_coin_id = same_block_coin_id
        self._fail_puzzle_hash = fail_puzzle_hash
        self._failed_puzzle_hash_request = False
        self.puzzle_solution_calls: List[Tuple[bytes32, int]] = []
        self.close_calls = 0
        self.await_closed_calls = 0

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

    async def get_coin_records_by_puzzle_hashes(self, puzzle_hashes: List[bytes32], *args: Any, **kwargs: Any):
        if (
            self._fail_puzzle_hash is not None
            and not self._failed_puzzle_hash_request
            and self._fail_puzzle_hash in puzzle_hashes
        ):
            self._failed_puzzle_hash_request = True
            raise RuntimeError("node request failed during sync")
        return await self._client.get_coin_records_by_puzzle_hashes(puzzle_hashes, *args, **kwargs)

    def close(self):
        self.close_calls += 1
        self._client.close()

    async def await_closed(self):
        self.await_closed_calls += 1
        await self._client.await_closed()

    def __getattr__(self, name: str):
        return getattr(self._client, name)


def _patch_node_client(
    monkeypatch: pytest.MonkeyPatch,
    fail_on_height_zero: bool = False,
    fail_method: str = "",
    fail_with: Optional[Exception] = None,
    same_block_coin_id: Optional[bytes32] = None,
    fail_puzzle_hash: Optional[bytes32] = None,
) -> List[RecordingNodeClient]:
    created: List[RecordingNodeClient] = []

    async def fake_get_node_client(full_node_rpc_port: Any) -> RecordingNodeClient:
        client = RecordingNodeClient(
            await mock_get_node_client(full_node_rpc_port),
            fail_on_height_zero=fail_on_height_zero,
            fail_method=fail_method,
            fail_with=fail_with,
            same_block_coin_id=same_block_coin_id,
            fail_puzzle_hash=fail_puzzle_hash,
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


def _p2_singleton_coins(sync_db_path: Path) -> List[Coin]:
    async def read() -> List[Coin]:
        async with open_sync_store(str(sync_db_path)) as sync_store:
            return await sync_store.get_p2_singletons()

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


def test_sync_finds_claimable_coins_after_interrupted_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    """A later sync finds claimable coins confirmed before the tip saved by a failed sync."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        launched = setup_launched_singleton(runner)
        launcher_id = launched.derivation.prefarm_info.launcher_id
        claimable_puzzle_hash = construct_p2_singleton(launcher_id).get_tree_hash()
        claimable_amounts = [12, 18]

        async def create_claimable_coins() -> Tuple[List[Coin], List[int]]:
            async with SpendSim.managed(Path("./sim.db")) as sim:
                sim_client = SimClient(sim)
                coins = await create_p2_singleton_coins(sim, sim_client, launcher_id, claimable_amounts)
                records = await sim_client.get_coin_records_by_puzzle_hashes(
                    [claimable_puzzle_hash], include_spent_coins=False
                )
                return coins, [int(record.confirmed_block_index) for record in records]

        created_coins, claimable_heights = asyncio.run(create_claimable_coins())
        assert len(created_coins) == len(claimable_amounts)
        assert {int(coin.amount) for coin in created_coins} == set(claimable_amounts)
        assert len(claimable_heights) == len(claimable_amounts)

        result = runner.invoke(
            cli,
            [
                "payment",
                "--filename",
                "advance.txt",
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
        spend_bundle = sign_unsigned_spend("advance.txt", [0, 1, 2])
        _pass_time(int(launched.derivation.prefarm_info.withdrawal_timelock))
        result = runner.invoke(cli, ["push_tx", "--spend-bundle", bytes(spend_bundle).hex()])
        assert result.exit_code == 0, result.output
        assert r"{'success': True, 'status': 'SUCCESS'}" in result.output

        failing_clients = _patch_node_client(monkeypatch, fail_puzzle_hash=claimable_puzzle_hash)
        result = runner.invoke(cli, ["sync", "--db-path", str(launched.sync_db_path)])
        assert result.exit_code == 1
        assert "RuntimeError: node request failed during sync" in result.output
        assert len(failing_clients) == 1

        saved_tip = _latest_singleton(launched.sync_db_path)
        assert saved_tip is not None

        async def saved_tip_height() -> int:
            async with SpendSim.managed(Path("./sim.db")) as sim:
                record = await SimClient(sim).get_coin_record_by_name(saved_tip.coin.name())
                assert record is not None
                return int(record.confirmed_block_index)

        assert asyncio.run(saved_tip_height()) > max(claimable_heights)

        _patch_node_client(monkeypatch)
        result = runner.invoke(cli, ["sync", "--db-path", str(launched.sync_db_path)])
        assert result.exit_code == 0, result.output

        stored_coins = _p2_singleton_coins(launched.sync_db_path)
        assert {coin.name() for coin in stored_coins} == {coin.name() for coin in created_coins}
        assert sum(int(coin.amount) for coin in stored_coins) == sum(claimable_amounts)


def test_sync_bad_configuration_closes_node_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """An invalid configuration exits non-zero and closes the node client."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("bad_configuration.txt").write_text("not a configuration")
        clients = _patch_node_client(monkeypatch)

        result = runner.invoke(
            cli,
            ["sync", "--configuration", "bad_configuration.txt", "--db-path", "./"],
        )

        assert result.exit_code == 1
        assert "ValueError: The configuration specified is not a recognizable format" in result.output
        assert "UnboundLocalError" not in result.output
        assert len(clients) == 1
        assert clients[0].close_calls == 1
        assert clients[0].await_closed_calls == 1


def test_sync_empty_database_without_configuration_closes_node_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty database directory without a configuration closes the node client."""
    runner = CliRunner()
    with runner.isolated_filesystem():
        Path("empty_db").mkdir()
        clients = _patch_node_client(monkeypatch)

        result = runner.invoke(cli, ["sync", "--db-path", "empty_db"])

        assert result.exit_code == 1
        assert "ValueError: Insufficient info to initialize DB" in result.output
        assert "UnboundLocalError" not in result.output
        assert len(clients) == 1
        assert clients[0].close_calls == 1
        assert clients[0].await_closed_calls == 1


def test_sync_missing_node_client_exits_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing node client exits non-zero with a connection message."""
    runner = CliRunner()

    async def fake_get_node_client(full_node_rpc_port: Any) -> None:
        return None

    monkeypatch.setattr(sync_commands, "get_node_client", fake_get_node_client)
    with runner.isolated_filesystem():
        result = runner.invoke(cli, ["sync", "--db-path", "./"])

        assert result.exit_code == 1
        assert "Unable to connect to the full node" in result.output
        assert "UnboundLocalError" not in result.output
