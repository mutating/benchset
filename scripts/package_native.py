"""Package native libraries.

Every package is a fresh snapshot, including when generated outputs already exist.
"""
import argparse
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.cargo import target_directory
from scripts.version import sync_version

ROOT = Path(__file__).resolve().parents[1]


def archive(source, destination):
    with zipfile.ZipFile(destination, 'w', zipfile.ZIP_DEFLATED) as output:
        for path in sorted(source.rglob('*')):
            if path.is_file():
                output.write(path, path.relative_to(source))


def fresh_directory(directory):
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--target', required=True)
    args = parser.parse_args()
    sync_version(ROOT)
    subprocess.run(['cargo', 'build', '--release', '--locked', '--target', args.target], cwd=ROOT, check=True)
    staging = ROOT / 'release-artifacts' / args.target
    fresh_directory(staging)
    cargo_output = target_directory(ROOT)
    source = cargo_output / args.target / 'release'
    (staging / 'lib').mkdir(exist_ok=True)
    for filename in ('libbenchset.a', 'benchset.lib', 'libbenchset.dylib', 'libbenchset.so',
                     'benchset.dll', 'benchset.dll.lib'):
        if (source / filename).exists():
            destination = staging / 'lib' / filename
            shutil.copy2(source / filename, destination)
            if filename.endswith('.dylib'):
                subprocess.run(['install_name_tool', '-id', '@rpath/' + filename, str(destination)], check=True)
                # Ship a valid ad-hoc signature for both Apple architectures.
                subprocess.run(['codesign', '--force', '--sign', '-', str(destination)], check=True)
    shutil.copytree(ROOT / 'include', staging / 'include', dirs_exist_ok=True)
    for filename in ('README.md', 'LICENSE'):
        shutil.copy2(ROOT / filename, staging / filename)
    (staging / 'native').mkdir(exist_ok=True)
    shutil.copy2(ROOT / 'native/reference-calibration.json', staging / 'native/reference-calibration.json')
    archive(staging, staging.parent / ('benchset-' + args.target + '.zip'))


if __name__ == '__main__':
    main()
