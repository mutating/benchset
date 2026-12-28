"""Run public typing examples so they cannot silently become stale."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(('fixture', 'expected_status'), [
    ('reference_positive.py', 0), ('measurement_positive.py', 0), ('reference_negative.py', 1),
])
def test_result_reference_public_type_contract(
    tmp_path: Path, fixture: str, expected_status: int,
) -> None:
    """Check reference types, client mode overrides and automatic constructor keywords with real mypy consumers."""
    source = Path(__file__).with_name(fixture)
    result = subprocess.run([
        sys.executable, '-m', 'mypy', '--strict', '--disallow-any-expr',
        '--follow-imports=silent', '--show-error-codes', '--no-error-summary',
        '--cache-dir', str(tmp_path / 'mypy-cache'), str(source),
    ], capture_output=True, text=True, check=False)
    assert result.returncode == expected_status, result.stdout + result.stderr
    assert not result.stderr
    if expected_status == 0:
        assert not result.stdout
    else:
        errors = result.stdout.splitlines()
        assert len(errors) == 7, result.stdout
        assert sum('[assignment]' in error for error in errors) == 2
        assert sum('[arg-type]' in error for error in errors) == 2
        assert any('"reference_machine"' in error and 'read-only' in error and '[misc]' in error for error in errors)
        for model in ('BenchmarkResult', 'Progress'):
            assert any(f'"{model}" has no attribute "dcos"' in error and '[attr-defined]' in error for error in errors)


def test_positive_result_reference_consumer_imports_without_native_code() -> None:
    """Typed metadata imports stay native-free; execution may load Rust for validation."""
    program = """
import ctypes
load_native = ctypes.CDLL
def forbidden(*args, **kwargs):
    raise AssertionError('typed metadata consumer must not load native code')
ctypes.CDLL = forbidden
from tests.typing import reference_positive
from benchset import BenchmarkResult
reference_positive.metadata(BenchmarkResult('single_core'))
ctypes.CDLL = load_native
reference_positive.main()
"""
    result = subprocess.run([sys.executable, '-c', program], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert not result.stdout
    assert not result.stderr
