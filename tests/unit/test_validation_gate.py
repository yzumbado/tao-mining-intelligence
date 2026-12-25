"""Regression tests for the cross-provider validation gate."""

from types import SimpleNamespace

import pytest

from scripts import validate_all_metrics as gate


def _mg(I, E, D, hotkeys):
    return SimpleNamespace(n=len(I), I=I, E=E, D=D, hotkeys=hotkeys)


class TestCanonicalEarningMiners:
    def test_excludes_owner_burn_validators_zero_incentive_and_zero_emission(self):
        mg = _mg(
            I=[0.10, 0.20, 0.30, 0.0, 0.1],
            E=[1.0, 1.0, 1.0, 1.0, 0.0],
            D=[0.0, 0.1, 0.0, 0.0, 0.0],
            hotkeys=['5miner', '5validator', '5Owner', '5inactive', '5noemit'],
        )
        assert gate._canonical_earning_miners(mg, '5Owner') == [0]

    def test_no_owner_match_keeps_all_earning_miners(self):
        mg = _mg(I=[0.1, 0.1], E=[1.0, 2.0], D=[0.0, 0.0], hotkeys=['5a', '5b'])
        assert gate._canonical_earning_miners(mg, '5owner') == [0, 1]


class TestSnapshotPrice:
    def test_decodes_little_endian_rao_price(self):
        bits = (123456789).to_bytes(8, 'little')
        assert gate._decode_alpha_price('0x' + bits.hex()) == pytest.approx(0.123456789)

    def test_snapshot_block_lookup_uses_block_hash_in_state_call(self, monkeypatch):
        calls = []

        def fake_rpc(method, params=None):
            calls.append((method, params))
            if method == 'chain_getBlockHash':
                return {'result': '0xblockhash'}
            return {'result': '0x' + (123456789).to_bytes(8, 'little').hex()}

        monkeypatch.setattr(gate, '_rpc_call', fake_rpc)
        price = gate._rpc_alpha_price_at_block(11, 9787673)

        assert price == pytest.approx(0.123456789)
        assert calls[0] == ('chain_getBlockHash', [9787673])
        assert calls[1][0] == 'state_call'
        assert calls[1][1][-1] == '0xblockhash'

    def test_unavailable_snapshot_state_returns_none(self, monkeypatch):
        monkeypatch.setattr(gate, '_rpc_call', lambda method, params=None: {'error': {'code': 4003}})
        monkeypatch.setattr(gate, '_archive_rpc_call', lambda method, params=None: {'error': {'code': 4003}})
        assert gate._rpc_alpha_price_at_block(1, 9787391) is None

    def test_snapshot_block_falls_back_to_archive_after_lite_state_pruned(self, monkeypatch):
        calls = []

        def lite_rpc(method, params=None):
            calls.append(('lite', method))
            return {'error': {'code': 4003}}

        def archive_rpc(method, params=None):
            calls.append(('archive', method))
            if method == 'chain_getBlockHash':
                return {'result': '0xblockhash'}
            return {'result': '0x' + (123456789).to_bytes(8, 'little').hex()}

        monkeypatch.setattr(gate, '_rpc_call', lite_rpc)
        monkeypatch.setattr(gate, '_archive_rpc_call', archive_rpc)

        assert gate._rpc_alpha_price_at_block(11, 9787673) == pytest.approx(0.123456789)
        assert calls[-2:] == [('archive', 'chain_getBlockHash'), ('archive', 'state_call')]
