"""Package assembly must publish the current files, not stale staging contents."""

import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from scripts import package_native


@pytest.fixture
def project(tmp_path: Path) -> Path:
    project = tmp_path / 'project'
    project.mkdir()
    checkout = Path(__file__).resolve().parents[1]
    (project / 'pyproject.toml').write_text('[project]\nversion = "1.2.3"\n')
    (project / 'Cargo.toml').write_text('[package]\nname = "benchset"\nversion = "0.0.0"\n')
    (project / 'README.md').write_text('benchset = "0.0.0"\n')
    (project / 'include').mkdir()
    for name in ('LICENSE', 'include/benchset.h', 'include/module.modulemap'):
        shutil.copy2(checkout / name, project / name)
    (project / 'native').mkdir()
    shutil.copy2(checkout / 'native/reference-calibration.json', project / 'native/reference-calibration.json')
    return project


@pytest.mark.parametrize('cargo_output', [None, 'relative-output', 'absolute-output'])
@pytest.mark.parametrize(('target', 'failure'), [
    ('aarch64-apple-darwin', None),
    ('x86_64-unknown-linux-gnu', None),
    ('x86_64-pc-windows-msvc', None),
    *[('aarch64-apple-darwin', command) for command in ('cargo', 'install_name_tool', 'codesign')],
])
def test_package_rebuilds_current_native_snapshot(
    project: Path, monkeypatch: pytest.MonkeyPatch, target: str, failure: Optional[str], cargo_output: Optional[str],
) -> None:
    """Rebuild portable archives from fresh target outputs and remove obsolete files.

    Distinct compiler outputs expose wrong-target or stale-library packaging.
    Fake compiler/linker commands leave the real copying, manifests and ZIP
    generation intact, so this covers repeat builds without requiring every SDK.
    Tool failures must propagate before replacing the published ZIP.
    Every platform archive must honor Cargo's selected output directory.
    """
    if cargo_output is None:
        monkeypatch.delenv('CARGO_TARGET_DIR', raising=False)
    else:
        monkeypatch.setenv('CARGO_TARGET_DIR', str(project / cargo_output) if cargo_output == 'absolute-output' else cargo_output)
    cargo_directory = project / (cargo_output or 'target')
    calibration = (project / 'native/reference-calibration.json').read_bytes()
    stale = project / 'release-artifacts' / target / 'lib/obsolete-library'
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b'obsolete')
    builds: List[str] = []
    products: Dict[str, bytes] = {}
    native_zip = project / 'release-artifacts' / ('benchset-' + target + '.zip')
    native_zip.write_bytes(b'previous native archive')

    def run(arguments: List[str], **_options: Any) -> subprocess.CompletedProcess:
        if arguments[0] == failure:
            if _options.get('check'):
                raise subprocess.CalledProcessError(7, arguments)
            return subprocess.CompletedProcess(arguments, 7)
        if arguments[0] == 'cargo':
            assert arguments[1] == 'build'
            assert '--locked' in arguments
            assert _options['cwd'] == project
            architecture = arguments[arguments.index('--target') + 1]
            builds.append(architecture)
            names = (['benchset.lib', 'benchset.dll', 'benchset.dll.lib'] if architecture.endswith('windows-msvc')
                     else ['libbenchset.a', 'libbenchset.dylib' if architecture.endswith('apple-darwin') else 'libbenchset.so'])
            output = cargo_directory / architecture / ('release' if '--release' in arguments else 'debug')
            output.mkdir(parents=True, exist_ok=True)
            for name in names:
                products[name] = (architecture + ':' + name).encode()
                (output / name).write_bytes(products[name])
        else:
            assert arguments[0] in ('install_name_tool', 'codesign')
        return subprocess.CompletedProcess(arguments, 0)

    monkeypatch.setattr(package_native, 'ROOT', project)
    monkeypatch.setattr(package_native.subprocess, 'run', run)
    monkeypatch.setattr(sys, 'argv', ['package_native.py', '--target', target])
    if failure:
        with pytest.raises(subprocess.CalledProcessError):
            package_native.main()
        assert native_zip.read_bytes() == b'previous native archive'
        return
    package_native.main()
    assert builds == [target]
    assert list(native_zip.parent.glob('*.zip')) == [native_zip]

    with zipfile.ZipFile(native_zip) as archive:
        assert set(archive.namelist()) == {
            *('lib/' + name for name in products),
            'include/benchset.h', 'include/module.modulemap',
            'README.md', 'LICENSE', 'native/reference-calibration.json',
        }
        for name, data in products.items():
            assert archive.read('lib/' + name) == data
        assert archive.read('include/benchset.h') == (project / 'include/benchset.h').read_bytes()
        assert archive.read('native/reference-calibration.json') == calibration
        assert archive.read('LICENSE') == (project / 'LICENSE').read_bytes()
        assert '1.2.3' in archive.read('README.md').decode()


@pytest.mark.parametrize(('script', 'options'), [
    ('package_native.py', ('--target',)),
    ('check_native_coverage.py', ('rust', '--llvm-tools')),
])
def test_native_tool_entrypoints_show_usage_without_invoking_compilers(
    tmp_path: Path, script: str, options: tuple,
) -> None:
    """Keep standalone native tooling wired to its CLI before any build or gate runs.

    A removed main call can make the coverage CI job silently succeed without
    checking anything. Help must work outside the checkout with no tools on PATH.
    """
    path = Path(__file__).resolve().parents[1] / 'scripts' / script
    # Older interpreters still need the installed tomli backport. On 3.11+,
    # exclude site packages too, so an editable install cannot mask bad imports.
    isolation = ['-I', *(['-S'] if sys.version_info >= (3, 11) else [])]
    result = subprocess.run([sys.executable, *isolation, str(path), '--help'], cwd=tmp_path,
                            env=dict(os.environ, PATH=''), capture_output=True, text=True, check=False, timeout=10)
    assert result.returncode == 0
    assert not result.stderr
    assert 'usage:' in result.stdout
    assert all(option in result.stdout for option in options)
