"""CLI syntax, terminal presentation and real module/console entry points."""

import argparse
import io
import locale
import os
import select
import signal
import subprocess
import sys
import sysconfig
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event, current_thread
from time import monotonic, sleep
from typing import Callable, Dict, List, Optional, TextIO, Tuple

import pytest

from benchset import (
    PI_REFERENCE_MACHINE,
    BenchmarkResult,
    BenchmarkRunner,
    Progress,
    Sample,
    __version__,
    cli,
)
from tests.helpers import mock_suite


@pytest.mark.skipif(os.name == 'nt', reason='POSIX pipe backpressure and subprocess SIGINT')
@pytest.mark.parametrize(('delivery', 'operation'), [
    ('process', 'render'), ('process', 'flush'), ('process', 'separator'), ('process', 'pending'),
    ('eligible-worker', 'render'), ('eligible-worker', 'flush'), ('eligible-worker', 'separator'),
])
def test_sigint_interrupts_blocked_intermediate_output(operation: str, delivery: str) -> None:  # noqa: PLR0915 — One pipe, delivery handshake and cancellation lifetime.
    """Ctrl+C interrupts every intermediate output operation before native is acknowledged.

    Fill a real pipe and keep its reader open without draining it. A proxy routes
    exactly the selected output operation into that pipe; stderr synchronizes
    SIGINT delivery. Unbuffered child output isolates this from shutdown flushes.
    A signal pending before handler restoration must bypass stdout altogether.
    The adversarial route selects the waiting worker when its mask permits it,
    which POSIX also allows for process-directed SIGINT. A helper waits for the
    main thread to enter write before delivery. It observes eligibility both
    before publication and while waiting, detecting a late block or early
    restore without depending on the kernel choosing a particular thread.
    Start the five-second cancellation bound after the helper confirms actual
    signal delivery; its startup rendezvous can itself be scheduled late. The
    helper stays non-daemon until that acknowledgement is written, so a fast
    cancellation cannot race interpreter shutdown and lose the confirmation.
    A cancellation timeout retains a fatal child stack dump for diagnosing I/O,
    signal-routing or interpreter-shutdown stalls.
    """
    reader, writer = os.pipe()
    command_reader, command_writer = os.pipe()
    process = None
    try:
        os.set_blocking(writer, False)
        try:
            while True:
                os.write(writer, b'x' * 4096)
        except BlockingIOError:
            pass
        os.set_blocking(writer, True)
        program = r'''
import signal
import sys
from benchset import cli

output = sys.stdout
operation = sys.argv[1]
def blocked_write():
    sys.stderr.write('blocked\n')
    sys.stderr.flush()
    output.write('x')

class Output:
    encoding = 'utf-8'
    def isatty(self): return False
    def write(self, text):
        if operation == 'render' or (operation in ('separator', 'pending') and text == '\n'):
            blocked_write()
        return len(text)
    def flush(self):
        if operation == 'flush': blocked_write()

previous = signal.getsignal(signal.SIGINT)
if operation == 'pending':
    install = signal.signal
    fired = []
    def deliver_before_restore(signum, handler):
        if (handler is previous or getattr(handler, '__name__', '') == 'interrupt_output') and not fired:
            fired.append(True)
            signal.raise_signal(signal.SIGINT)
        return install(signum, handler)
    signal.signal = deliver_before_restore
sys.stdout = Output()
try:
    status = cli.main(['--warmup=0', '--duration=.1'])
finally:
    sys.stdout = output
assert signal.getsignal(signal.SIGINT) is previous
raise SystemExit(status)
'''
        if delivery == 'eligible-worker':
            routing = r'''
import os, queue, threading, time
parked, waiting = threading.Event(), []
class Messages(queue.Queue):
    def put(self, *args, **kwargs):
        waiting[:] = [threading.get_ident(), signal.SIGINT not in signal.pthread_sigmask(signal.SIG_BLOCK, [])]
        return super().put(*args, **kwargs)
class Acknowledgement(threading.Event):
    def wait(self, timeout=None):
        waiting[1] |= signal.SIGINT not in signal.pthread_sigmask(signal.SIG_BLOCK, [])
        parked.set()
        return super().wait(timeout)
cli.Queue, cli.ResultEvent = Messages, Acknowledgement
def deliver():
    signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGINT])
    if not os.read(int(sys.argv[2]), 1): return
    assert parked.wait(5), 'observer never waited for acknowledgement'
    main = threading.main_thread().ident
    deadline = time.monotonic() + 5
    while True:
        frame = sys._current_frames().get(main)
        if frame and frame.f_code is blocked_write.__code__ and frame.f_lineno == blocked_write.__code__.co_firstlineno + 3:
            break
        assert time.monotonic() < deadline, 'main thread never entered blocked write'
        time.sleep(.001)
    signal.pthread_kill(waiting[0] if waiting[1] else main, signal.SIGINT)
    sys.stderr.write('delivered\n')
    sys.stderr.flush()
threading.Thread(target=deliver, daemon=False).start()
'''
            program = program.replace('output = sys.stdout', routing + '\noutput = sys.stdout', 1)
        process = subprocess.Popen([sys.executable, '-u', '-c', program, operation, str(command_reader)],
                                   pass_fds=(command_reader,), stdout=writer, stderr=subprocess.PIPE, text=True,
                                   env=dict(os.environ, PYTHONFAULTHANDLER='1'))
        os.close(writer)
        writer = -1
        assert process.stderr is not None
        if operation == 'pending':
            assert process.wait(timeout=CLI_PROCESS_TIMEOUT) == 130
            diagnostics = process.stderr.read()
            assert 'single_core' in diagnostics
            assert 'Full Pi equivalent :' in diagnostics
            assert 'blocked' not in diagnostics
            return
        assert select.select([process.stderr], [], [], CLI_PROCESS_TIMEOUT)[0], 'output operation was never reached'
        assert process.stderr.readline() == 'blocked\n'
        wait_for_blocked_stdout(process)
        if delivery == 'eligible-worker':
            os.write(command_writer, b'!')
            assert select.select([process.stderr], [], [], CLI_PROCESS_TIMEOUT)[0], 'SIGINT was never delivered'
            confirmation = process.stderr.readline()
            assert confirmation == 'delivered\n', confirmation
        else:
            process.send_signal(signal.SIGINT)
        try:
            status = process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.send_signal(signal.SIGABRT)
            _output, diagnostic = process.communicate(timeout=5)
            pytest.fail('CLI did not finish cancellation within five seconds:\n' + diagnostic)
        assert status == 130
        assert not process.stderr.read()
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.communicate()
        if writer >= 0:
            os.close(writer)
        os.close(reader)
        os.close(command_reader)
        os.close(command_writer)

# Content checks allow slow interpreter startup on shared runners. Cancellation
# and terminal-disconnect responsiveness retain their separate 5-second bounds.
CLI_PROCESS_TIMEOUT = 30


def wait_for_blocked_stdout(process: subprocess.Popen) -> None:
    if sys.platform != 'linux':
        return
    # A Python frame can reach output.write before entering the kernel.
    # The child writes one byte to stdout after reporting that it is ready.
    syscall = Path('/proc') / str(process.pid) / 'syscall'
    deadline = monotonic() + CLI_PROCESS_TIMEOUT
    while monotonic() < deadline:
        try:
            fields = syscall.read_text(encoding='ascii').split()
        except (FileNotFoundError, PermissionError):
            return
        if len(fields) > 3 and int(fields[1], 16) == 1 and int(fields[3], 16) == 1:
            return
        sleep(0.001)
    pytest.fail('child never reached its blocked stdout write')


def assert_short_cli_completed_or_no_work(
    result: subprocess.CompletedProcess, names: List[str], warmup: float, encoding: str = 'utf-8',
) -> None:
    output = result.stdout.decode(encoding) if isinstance(result.stdout, bytes) else result.stdout
    errors = result.stderr.decode(encoding) if isinstance(result.stderr, bytes) else result.stderr
    output, errors = output.replace('\r\n', '\n'), errors.replace('\r\n', '\n')
    assert '\r' not in output + errors
    assert '\x1b' not in output + errors
    output, errors = check_suite_summary(output, errors, names, result.returncode)
    completed = output.rstrip().split('\n\n') if output else []
    failed = errors.rstrip().split('\n\n') if errors else []
    if failed:
        assert result.returncode == 1
        assert len(failed) == 1
        assert len(completed) < len(names)
    else:
        assert result.returncode == 0, errors
        assert len(completed) == len(names)
    for index, section in enumerate(completed + failed):
        check_cli_section(section, names[index], warmup, encoding, index < len(completed))


def check_suite_summary(output: str, errors: str, names: List[str], code: int) -> Tuple[str, str]:
    summaries = [line for line in (output + errors).splitlines() if line.startswith('Full Pi equivalent')]
    if summaries:
        assert len(names) == 2
        assert len(summaries) == 1
        if code == 0:
            assert float(summaries[0].split(' : ')[1].split()[0]) > 0
        else:
            assert summaries[0].split(' : ')[1] in ('—', '-', '\\u2014')
        output = '\n'.join(line for line in output.splitlines() if not line.startswith('Full Pi equivalent')).rstrip()
        errors = '\n'.join(line for line in errors.splitlines() if not line.startswith('Full Pi equivalent')).rstrip()
    return output, errors


def check_cli_section(section: str, name: str, warmup: float, encoding: str, completed: bool) -> None:
    table, samples = section.split('Samples:\n')
    fields = {key.strip(): value.strip() for key, value in (
        line.split(' : ', 1) for line in table.splitlines()
    )}
    assert len(fields) == len(table.splitlines())
    assert fields['Benchmark'] == name
    assert fields['Version'] == __version__
    assert fields['Reference machine'] == f'{PI_REFERENCE_MACHINE.name} ({PI_REFERENCE_MACHINE.short_name})'
    assert float(fields['Warmup seconds']) == warmup
    assert float(fields['Measurement seconds']) == 0.03
    assert fields['Unit'] == 'iterations/s'
    if completed:
        assert fields['Reason'] in ('—', '-', '\\u2014')
        assert fields['Status'] == 'completed'
        number, unit = fields['Pi equivalent'].split(' \u00d7 ' if encoding == 'utf-8' else ' x ')
        assert float(number) > 0
        assert unit == 'pi'
    else:
        # A delayed worker may miss the short measurement window entirely.
        unavailable = fields['Score']
        assert unavailable in ('—', '-', '\\u2014')
        assert fields['Status'] == 'failed'
        assert fields['Reason'] == 'measurement window was too short to complete any work'
        assert fields['Success'] == fields['Unstable'] == 'False'
        assert fields['Iterations'] == '0'
        assert fields['Score'] == fields['Pi equivalent'] == fields['Variation percent'] == unavailable
        if warmup == 0:
            assert fields['Checksum'] == '0'
        if samples != '  ' + unavailable:
            rows = [[cell.strip() for cell in row.split('|')] for row in samples.splitlines()]
            assert rows[0] == ['elapsed s', 'duration s', 'iterations', 'iterations/s']
            for elapsed, duration, iterations, rate in rows[1:]:
                assert float(elapsed) >= 0
                assert float(duration) > 0
                assert int(iterations) == float(rate) == 0

@pytest.mark.parametrize('encoding', ['ascii', 'cp1251', 'utf-8'])
@pytest.mark.parametrize('newline', ['\n', '\r\n'])
@pytest.mark.parametrize('errors', ['strict', 'backslashreplace'])
def test_short_cli_no_work_check_uses_actual_stream_fallbacks(encoding: str, errors: str, newline: str) -> None:
    failed = BenchmarkResult(
        'single_core', status='failed', reason='measurement window was too short to complete any work',
        warmup_seconds=0, measurement_seconds=0.03,
    )
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding=encoding, errors=errors, newline=newline)
    cli.render(failed, stream)
    stream.flush()
    encoded_errors = buffer.getvalue()
    stream.detach()
    assert_short_cli_completed_or_no_work(subprocess.CompletedProcess([], 1, b'', encoded_errors),
                                         ['single_core'], 0, encoding)


def test_concurrent_settings_keep_arguments_and_process_streams_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    arguments, errors = ['benchset'], sys.stderr
    monkeypatch.setattr(sys, 'argv', arguments)
    first_entered, second_entered, first_done = Event(), Event(), Event()
    original_settings = cli.Settings
    original_parse = argparse.ArgumentParser.parse_args

    def parse(parser: argparse.ArgumentParser, args: Optional[List[str]] = None,
              namespace: Optional[argparse.Namespace] = None) -> argparse.Namespace:
        assert sys.stderr is errors, 'argument lookup must not redirect another thread\'s errors'
        return original_parse(parser, args, namespace)

    def construct(**kwargs: object) -> cli.Settings:
        if current_thread().name.endswith('_0'):
            first_entered.set()
            assert second_entered.wait(5)
        else:
            second_entered.set()
            assert first_done.wait(5)
        return original_settings(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cli, 'Settings', construct)
    monkeypatch.setattr(argparse.ArgumentParser, 'parse_args', parse)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='settings') as executor:
        first = executor.submit(cli.settings, ['--bench=single_core', '--duration=1'])
        try:
            assert first_entered.wait(5)
            second = executor.submit(cli.settings, ['--bench=multi_core', '--duration=2'])
            one = first.result(timeout=5)
        finally:
            first_done.set()
            second_entered.set()
        two = second.result(timeout=5)
    assert (one.bench, one.duration) == ('single_core', 1)
    assert (two.bench, two.duration) == ('multi_core', 2)
    assert sys.argv is arguments
    assert sys.stderr is errors


@pytest.fixture(params=['module', 'console'])
def invocation(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Tuple[List[str], Dict[str, str]]:
    # PTY progress markers and help wrapping must not inherit the host's width.
    environment = dict(os.environ, PYTHONIOENCODING='utf-8', COLUMNS='80')
    # Require explicit decoding of the child's UTF-8 even on UTF-8-mode hosts.
    monkeypatch.setattr(subprocess, '_text_encoding', lambda: 'ascii', raising=False)
    monkeypatch.setattr(locale, 'getpreferredencoding', lambda *_arguments: 'ascii')
    if request.param == 'module':
        command = [sys.executable, '-m', 'benchset']
    else:
        script = Path(sysconfig.get_path('scripts')) / ('benchset.exe' if os.name == 'nt' else 'benchset')
        assert script.is_file(), 'Install the package before testing its console entry point'
        command = [str(script)]
        # This black-box consumer uses the installed copy. Its separate source
        # paths must not enter the checkout's runtime coverage inventory.
        environment.pop('COVERAGE_PROCESS_START', None)
        environment.pop('COVERAGE_FILE', None)
    return command, environment


@pytest.mark.parametrize('option', ['-h', '--help', '--version'])
def test_information_is_complete_and_has_no_stderr(
    invocation: Tuple[List[str], Dict[str, str]], option: str,
) -> None:
    command, environment = invocation
    result = subprocess.run([*command, option], env=environment, capture_output=True,
                            encoding='utf-8', check=False, timeout=CLI_PROCESS_TIMEOUT)
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    if option == '--version':
        assert result.stdout == __version__ + '\n'
    else:
        text = ' '.join(result.stdout.split())
        for value in ('all', 'single_core', 'multi_core', '--warmup SECONDS', '--duration SECONDS',
                      'default: 120', 'default: 60', 'zero allowed', 'positive',
                      'Pi equivalent', '0.5', 'twice', '6 minutes', 'Ctrl+C', '130', 'Examples:'):
            assert value in text
        assert '[WARMUP]' not in text  # A supplied option requires its value.


@pytest.mark.parametrize(('arguments', 'diagnostic'), [
    (['--unknown'], '--unknown'), (['single_core'], 'single_core'), (['--'], '--'),
    (['--bench'], '--bench'), (['--warmup'], '--warmup'), (['--duration'], '--duration'),
    (['--warmup', '--duration', '.03'], '--warmup'),
    (['--bench', 'missing'], 'all'), (['--bench=single-core'], 'single_core'),
    (['--bench='], 'invalid choice'), (['--bench=ALL'], 'invalid choice'),
    (['--warmup='], '--warmup'), (['--duration='], '--duration'),
    (['--warmup', 'oops'], '--warmup'), (['--duration', 'oops'], '--duration'),
    (['--duration', '0,03'], 'number of seconds'),
    (['--warmup', '-1'], 'nonnegative'), (['--duration', '-1'], 'positive'),
    (['--duration', '0'], 'positive'), (['--duration=-0.0'], 'positive'),
    (['--warmup=nan'], 'finite'), (['--duration=nan'], 'finite'),
    (['--warmup=inf'], 'finite'), (['--duration=-inf'], 'finite'),
    (['--warmup=1e9999'], 'finite'), (['--duration=1e9999'], 'finite'),
])
def test_invalid_arguments_are_actionable_without_a_traceback(
    invocation: Tuple[List[str], Dict[str, str]], arguments: List[str], diagnostic: str,
) -> None:
    command, environment = invocation
    result = subprocess.run([*command, *arguments], env=environment, capture_output=True,
                            encoding='utf-8', check=False, timeout=CLI_PROCESS_TIMEOUT)
    assert result.returncode == 2
    assert not result.stdout
    assert 'usage: benchset' in result.stderr
    assert 'benchset: error:' in result.stderr
    assert diagnostic in result.stderr
    assert 'Traceback' not in result.stderr


@pytest.mark.parametrize('benchmark', [None, 'all', 'single_core', 'multi_core'])
@pytest.mark.parametrize('equals', [False, True])
@pytest.mark.parametrize('warmup', ['0', '2e-2'])
def test_real_entrypoints_accept_selection_order_numeric_forms_and_redirected_output(
    invocation: Tuple[List[str], Dict[str, str]], benchmark: Optional[str], equals: bool, warmup: str,
) -> None:
    command, environment = invocation
    options = [('duration', '3e-2'), ('warmup', warmup)]
    if benchmark is not None:
        options.append(('bench', benchmark))
    arguments = [part for name, value in options for part in (
        [f'--{name}={value}'] if equals else ['--' + name, value]
    )]
    result = subprocess.run([*command, *arguments], env=environment, capture_output=True,
                            check=False, timeout=CLI_PROCESS_TIMEOUT)
    names = ['single_core', 'multi_core'] if benchmark is None or benchmark == 'all' else [benchmark]
    assert_short_cli_completed_or_no_work(result, names, float(warmup))


@pytest.mark.parametrize(('benchmark', 'unit'), [
    ('memory_bandwidth', 'GB/s'), ('memory_latency', 'ns/access'),
])
def test_real_entrypoints_report_memory_benchmarks(
    invocation: Tuple[List[str], Dict[str, str]], benchmark: str, unit: str,
) -> None:
    command, environment = invocation
    result = subprocess.run([*command, '--bench', benchmark, '--warmup', '0', '--duration', '0.2'],
                            env=environment, capture_output=True, encoding='utf-8', check=False,
                            timeout=CLI_PROCESS_TIMEOUT)
    assert result.returncode == 0, result.stderr
    assert not result.stderr
    assert 'Full Pi equivalent' not in result.stdout
    metadata, samples = result.stdout.split('Samples:\n')
    fields = {key.strip(): value for key, value in (line.split(' : ', 1) for line in metadata.splitlines())}
    assert fields['Benchmark'] == benchmark
    assert fields['Status'] == 'completed'
    assert fields['Unit'] == unit
    assert float(fields['Score'].replace(',', '')) > 0
    assert int(fields['Iterations'].replace(',', '')) > 0
    assert float(fields['Pi equivalent'].split()[0]) > 0
    assert 'iterations/s' in samples.splitlines()[0]


def test_defaults_repeated_options_and_environment_independence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: List[Tuple[str, float, float]] = []

    def execute(_self: BenchmarkRunner, benchmark: str, *, warmup_seconds: float,
                measurement_seconds: float, **_kwargs: object) -> BenchmarkResult:
        calls.append((benchmark, warmup_seconds, measurement_seconds))
        return BenchmarkResult(benchmark, status='completed', score=1, pi_equivalent=1)

    monkeypatch.setattr(BenchmarkRunner, 'run', execute)
    mock_suite(monkeypatch)
    monkeypatch.setenv('BENCHSET_WARMUP', '0')
    monkeypatch.setenv('BENCHSET_DURATION', '0')
    assert cli.main([]) == 0
    assert calls == [('single_core', 120, 60), ('multi_core', 120, 60)]
    output = capsys.readouterr()
    assert not output.err
    sections = output.out.rstrip('\n').split('\n\n')
    assert len(sections) == 3
    assert sections[0].startswith('Benchmark')
    assert sections[1].startswith('Benchmark')
    assert sections[2] == 'Full Pi equivalent : 1 × pi'  # noqa: RUF001
    calls.clear()
    assert cli.main(['--bench=all', '--bench', 'multi_core', '--warmup=0.5', '--warmup=-0.0',
                     '--duration=2', '--duration', '+.03']) == 0
    assert calls == [('multi_core', -0.0, 0.03)]


@pytest.mark.parametrize(('arguments', 'message'), [
    (['--warmup=oops'], 'argument --warmup: must be a number of seconds'),
    (['--duration=oops'], 'argument --duration: must be a number of seconds'),
    (['--warmup', '-1e-3'], '--warmup must be finite and nonnegative'),
    (['--warmup=nan'], '--warmup must be finite and nonnegative'),
    (['--duration=0'], '--duration must be finite and positive'),
    (['--duration', '-NaN'], '--duration must be finite and positive'),
])
def test_programmatic_cli_rejects_invalid_durations_with_option_diagnostic(
    arguments: List[str], message: str, capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(arguments) == 2
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err.startswith('usage: benchset ')
    assert captured.err.splitlines()[-1] == 'benchset: error: ' + message


def test_cli_help_keeps_explanations_and_copyable_examples_on_separate_lines(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv('COLUMNS', '80')
    # A calling application's argv must not change the CLI's displayed name.
    monkeypatch.setattr(sys, 'argv', ['embedding-application'])
    assert cli.main(['--help']) == 0
    captured = capsys.readouterr()
    assert not captured.err
    paragraphs = captured.out.strip().split('\n\n')
    assert paragraphs[0].startswith('usage: benchset ')
    assert paragraphs[1] == 'Sustained CPU and memory performance relative to Raspberry Pi 5.'
    assert paragraphs[-2].splitlines() == [
        'Higher iterations/s is faster. Pi equivalent: 0.5 = half the Pi speed; 2 = twice.',
        'Higher GB/s and lower ns/access are faster in the memory benchmarks.',
        'With no options, runs single_core then multi_core (about 6 minutes total).',
        'Ctrl+C cancels the run.',
        'Exit codes: 0 success, 1 failed, 2 invalid arguments, 130 cancelled.',
    ]
    assert paragraphs[-1].splitlines() == [
        'Examples:',
        '  benchset --bench single_core',
        '  benchset --bench multi_core --warmup 120 --duration 60',
        '  benchset --warmup 0 --duration 1  # quick smoke test',
    ]
    options = ' '.join(paragraphs[2].split())
    for entry in (
        '--bench {all,single_core,multi_core,memory_bandwidth,memory_latency} Benchmark to run (default: all).',
        '--warmup SECONDS Warmup excluded from the score (default: 120; zero allowed).',
        '--duration SECONDS Measurement duration, must be positive (default: 60).',
    ):
        assert entry in options


@pytest.mark.parametrize('benchmark', ['single_core', 'multi_core'])
def test_cli_worker_exception_retains_benchmark_and_stops_the_suite(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], benchmark: str,
) -> None:
    calls: List[str] = []

    def fail(_runner: BenchmarkRunner, name: str, **_options: object) -> BenchmarkResult:
        calls.append(name)
        raise RuntimeError('backend unavailable')

    monkeypatch.setattr(BenchmarkRunner, 'run', fail)
    mock_suite(monkeypatch)
    assert cli.main(['--bench', benchmark]) == 1
    captured = capsys.readouterr()
    assert not captured.out
    fields = {key.strip(): value for key, value in (
        line.split(' : ', 1) for line in captured.err.split('Samples:\n')[0].splitlines()
    )}
    assert fields['Benchmark'] == benchmark
    assert fields['Status'] == 'failed'
    assert fields['Reason'] == 'backend unavailable'
    assert fields['Score'] == fields['Pi equivalent'] == '—'
    assert calls == [benchmark]


@pytest.mark.parametrize('arguments', [
    ['--warmup', '.0', '--duration', ' .03 '],
    ['--war=0', '--dur=3e-2', '--ben=single_core'],
    ['--bench', 'single_core', '--warmup=+0', '--duration=0.03'],
])
def test_equivalent_numeric_spellings_and_standard_argparse_forms(arguments: List[str]) -> None:
    settings = cli.settings(arguments)
    assert settings.warmup == 0
    assert settings.duration == 0.03


@pytest.mark.parametrize('value', ['-0e0', '-0E-5', '-0.', '-0.e+12', '-0_0e0'])
@pytest.mark.parametrize('equals', [False, True])
def test_negative_zero_has_equivalent_cli_spellings(
    invocation: Tuple[List[str], Dict[str, str]], value: str, equals: bool,
) -> None:
    command, environment = invocation
    option = ['--warmup=' + value] if equals else ['--warmup', value]
    result = subprocess.run([*command, '--bench=single_core', '--duration=.03', *option],
                            env=environment, capture_output=True, encoding='utf-8', check=False, timeout=CLI_PROCESS_TIMEOUT)
    assert_short_cli_completed_or_no_work(result, ['single_core'], float(value))


@pytest.mark.parametrize(('option', 'value', 'diagnostic'), [
    ('--warmup', '-1e-3', 'nonnegative'), ('--duration', '-1e-3', 'positive'),
    ('--warmup', '-Inf', 'finite'), ('--duration', '-NaN', 'finite'),
])
def test_negative_numeric_values_reach_their_option_validator(
    invocation: Tuple[List[str], Dict[str, str]], option: str, value: str, diagnostic: str,
) -> None:
    command, environment = invocation
    result = subprocess.run([*command, option, value], env=environment, capture_output=True,
                            encoding='utf-8', check=False, timeout=CLI_PROCESS_TIMEOUT)
    assert result.returncode == 2
    assert not result.stdout
    assert option in result.stderr
    assert diagnostic in result.stderr


@pytest.mark.parametrize('encoding', ['ascii', 'cp1251'])
def test_real_redirected_output_supports_non_unicode_encodings(
    invocation: Tuple[List[str], Dict[str, str]], encoding: str,
) -> None:
    command, environment = invocation
    environment['PYTHONIOENCODING'] = encoding + ':strict'
    result = subprocess.run([*command, '--bench=single_core', '--warmup=0', '--duration=.03'],
                            env=environment, capture_output=True, check=False, timeout=CLI_PROCESS_TIMEOUT)
    assert_short_cli_completed_or_no_work(result, ['single_core'], 0, encoding)


@pytest.mark.parametrize(('option', 'value'), [
    ('--warmup', '1e300'), ('--duration', '1e300'), ('--duration', '5e-324'),
])
def test_native_duration_limits_report_failure_and_stop_the_suite(
    invocation: Tuple[List[str], Dict[str, str]], option: str, value: str,
) -> None:
    command, environment = invocation
    result = subprocess.run([*command, '--warmup=0', '--duration=.03', option, value],
                            env=environment, capture_output=True, encoding='utf-8', check=False, timeout=CLI_PROCESS_TIMEOUT)
    assert result.returncode == 1
    assert not result.stdout
    assert 'failed' in result.stderr
    assert 'Reason' in result.stderr
    assert 'multi_core' not in result.stderr
    assert 'Traceback' not in result.stderr


@pytest.mark.parametrize('encoding', ['ascii', 'cp1251', 'utf-8'])
def test_render_handles_real_stream_encodings_without_losing_values(encoding: str) -> None:
    result = BenchmarkResult('single_core', status='completed', reason='Причина',
                             score=123.5, pi_equivalent=0.5,
                             samples=(Sample(1.0, 1.0, 123, 123.5),))
    buffer = io.BytesIO()
    stream = io.TextIOWrapper(buffer, encoding=encoding)
    cli.render(result, stream)
    cli.render(replace(result, samples=(), score=None, pi_equivalent=None), stream)
    stream.flush()
    text = buffer.getvalue().decode(encoding)
    assert '123.500' in text
    assert ('0.5 \u00d7 pi' if encoding == 'utf-8' else '0.5 x pi') in text
    assert ('Причина' if encoding != 'ascii' else '\\u041f') in text
    assert ('  —' if encoding != 'ascii' else '  -') in text.splitlines()
    stream.detach()


@pytest.mark.parametrize('ignored', [False, True])
def test_intermediate_output_preserves_caller_sigint_policy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], ignored: bool,
) -> None:
    """Custom and ignored Ctrl+C during output keep the suite running and restore the caller's policy."""
    mock_suite(monkeypatch)
    monkeypatch.setattr(BenchmarkRunner, 'run', lambda _self, name, **_options:
                        BenchmarkResult(name, status='completed', score=1, pi_equivalent=1))
    calls: List[int] = []
    handler = signal.SIG_IGN if ignored else lambda signum, _frame: calls.append(signum)
    previous = signal.signal(signal.SIGINT, handler)
    render = cli.render

    def interrupted_render(result: BenchmarkResult, stream: TextIO) -> None:
        if result.benchmark == 'single_core':
            signal.raise_signal(signal.SIGINT)
        render(result, stream)

    monkeypatch.setattr(cli, 'render', interrupted_render)
    try:
        assert cli.main(['--warmup=0', '--duration=.01']) == 0
        assert calls == ([] if ignored else [signal.SIGINT])
        assert signal.getsignal(signal.SIGINT) is handler
    finally:
        signal.signal(signal.SIGINT, previous)
    captured = capsys.readouterr()
    assert 'single_core' in captured.out
    assert 'multi_core' in captured.out
    assert 'Full Pi equivalent' in captured.out
    assert not captured.err


@pytest.mark.parametrize('boundary', ['handler', 'render', 'restore'])
def test_repeated_sigint_at_output_handoff_waits_for_native_cleanup(boundary: str) -> None:
    """A second Ctrl+C cannot escape cleanup after the output handler takes over.

    Interrupt after installing the caller's handler, while rendering, or before
    reinstating the CLI handler, then interrupt join with native cleanup blocked.
    An independent worker completion event detects premature return even if an
    interrupted Thread.join incorrectly reports the thread as stopped.
    """
    program = 'BOUNDARY = ' + repr(boundary) + '''
import signal
from threading import Event, Thread
from benchset import BenchmarkRunner, cli
from benchset._native import Native

entered, release, finished = (Event() for _ in range(3))
runner, workers = BenchmarkRunner(), []
free, install = Native.free, signal.signal
previous = signal.getsignal(signal.SIGINT)
armed = True
outputting = False
def interrupted_install(signum, handler):
    global armed, outputting
    if BOUNDARY == 'restore' and outputting and handler is not previous and armed:
        armed = False
        signal.raise_signal(signal.SIGINT)
    old = install(signum, handler)
    is_output = handler is previous or getattr(handler, '__name__', '') == 'interrupt_output'
    if is_output: outputting = True
    if BOUNDARY == 'handler' and is_output and armed:
        armed = False
        signal.raise_signal(signal.SIGINT)
    return old
def blocked_free(self, *args, **kwargs):
    free(self, *args, **kwargs)
    entered.set()
    assert release.wait(5), 'cleanup was never released'
def interrupted_render(*args):
    signal.raise_signal(signal.SIGINT)
class Worker(Thread):
    armed = True
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        workers.append(self)
    def run(self):
        try:
            super().run()
        finally:
            finished.set()
    def join(self, *args, **kwargs):
        if self.armed:
            self.armed = False
            assert entered.wait(5), 'native cleanup was never reached'
            signal.raise_signal(signal.SIGINT)
            release.set()
        return super().join(*args, **kwargs)
Native.free = blocked_free
signal.signal = interrupted_install
cli.Thread = Worker
cli.BenchmarkRunner = lambda: runner
if BOUNDARY == 'render': cli.render = interrupted_render
try:
    code = cli.main(['--warmup=0', '--duration=.1'])
    assert finished.is_set(), 'CLI returned before native cleanup'
    assert runner._active is None, 'CLI returned with runner ownership still claimed'
    assert signal.getsignal(signal.SIGINT) is previous
    assert code == 130
finally:
    release.set()
    for worker in workers: Thread.join(worker, timeout=5)
'''
    result = subprocess.run([sys.executable, '-c', program], capture_output=True,
                            text=True, check=False, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not result.stderr


@pytest.mark.parametrize('stage', ['start', 'join'])
def test_sigint_at_worker_lifecycle_boundaries_waits_for_teardown(stage: str) -> None:
    """Defer Ctrl+C until the CLI's worker has actually stopped, then restore SIGINT.

    Events force interruption immediately after startup or at join with teardown
    still blocked. A separate completion witness avoids trusting Thread's own
    bookkeeping after an interrupted join. The child contains real signals and
    always releases its fake backend, so this needs neither CPU work nor sleeps.
    """
    program = 'STAGE = ' + repr(stage) + '''
import signal
from threading import Event, Thread
from benchset import BenchmarkResult, cli
entered, cancelled, release, finished = (Event() for _ in range(4))
workers = []
class Runner:
    def cancel(self): cancelled.set()
    def run(self, name, **options):
        entered.set()
        if STAGE == 'start':
            assert cancelled.wait(5), 'the CLI did not cancel its live worker'
            return BenchmarkResult(name, status='cancelled', workers=1)
        return BenchmarkResult(name, status='completed', score=1, pi_equivalent=1, workers=1)
class Worker(Thread):
    armed = True
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        workers.append(self)
    def start(self):
        super().start()
        if STAGE == 'start':
            assert entered.wait(2)
            signal.raise_signal(signal.SIGINT)
    def run(self):
        try:
            super().run()
            if STAGE == 'join': assert release.wait(5)
        finally:
            finished.set()
    def join(self, *args, **kwargs):
        if STAGE == 'join' and self.armed:
            self.armed = False
            signal.raise_signal(signal.SIGINT)
            release.set()
        return super().join(*args, **kwargs)
cli.BenchmarkRunner = Runner
cli.Thread = Worker
signal.signal(signal.SIGINT, signal.default_int_handler)
try:
    code = cli.main(['--bench', 'single_core', '--warmup', '0', '--duration', '1'])
    assert finished.is_set(), 'CLI returned before worker teardown'
    assert workers and all(not worker.is_alive() for worker in workers)
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert code == 130
finally:
    cancelled.set()
    release.set()
    for worker in workers: Thread.join(worker, timeout=5)
'''
    result = subprocess.run([sys.executable, '-c', program], capture_output=True,
                            text=True, check=False, timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'Traceback' not in result.stderr


def test_sample_columns_and_result_labels_align_even_with_large_values() -> None:
    """Keep every diagnostic readable and correctly labeled across wide numeric values.

    Checking values as well as alignment rejects a blank/missing column or a
    mislabeled result that would still form a visually well-aligned table.
    """
    result = BenchmarkResult('multi_core', status='completed', score=123.5, pi_equivalent=2,
                             workers=2**32 - 1, warmup_seconds=1.25, measurement_seconds=3.5,
                             elapsed_seconds=4321.123456, iterations=2**64 - 9, checksum=2**64 - 3,
                             variation_percent=12.25, unstable=True,
                             samples=(Sample(1, 1, 1, 1),
                                      Sample(123456.123456, 123455.123456, 2**64 - 1, 123456789.123)))
    output = io.StringIO()
    cli.render(result, output)
    fields, samples = output.getvalue().split('Samples:\n')
    assert len({line.index(' : ') for line in fields.splitlines()}) == 1
    records = {key.strip(): value.strip() for key, value in
               (line.split(' : ', 1) for line in fields.splitlines())}
    assert records == {
        'Benchmark': 'multi_core', 'Version': __version__, 'Status': 'completed', 'Success': 'True',
        'Reason': '—', 'Score': '123.500', 'Unit': 'iterations/s',
        'Reference machine': 'Raspberry Pi 5 Model B Rev 1.0 (pi)', 'Pi equivalent': '2 \u00d7 pi',
        'Workers': '4294967295', 'Warmup seconds': '1.25', 'Measurement seconds': '3.5',
        'Actual measurement seconds': '4321.123456', 'Iterations': '18446744073709551607',
        'Checksum': '18446744073709551613', 'Variation percent': '12.250', 'Unstable': 'True',
    }
    rows = samples.splitlines()
    assert len(rows) == 3
    assert len({tuple(index for index, character in enumerate(row) if character == '|') for row in rows}) == 1
    assert str(2**64 - 1) in rows[-1]
    assert '123,456,789.123' in rows[-1]
    assert [[cell.strip() for cell in row.split('|')] for row in rows] == [
        ['elapsed s', 'duration s', 'iterations', 'iterations/s'],
        ['1.000000', '1.000000', '1', '1.000'],
        ['123456.123456', '123455.123456', '18446744073709551615', '123,456,789.123'],
    ]


@pytest.mark.parametrize('status', ['completed', 'failed', 'cancelled'])
def test_result_calibration_links_keep_cli_output_compact(status: str) -> None:
    result = BenchmarkResult('single_core', status=status)
    output = io.StringIO()
    cli.render(result, output)
    text = output.getvalue()
    assert text.count('Reference machine') == 1
    assert f'{result.reference_machine.name} ({result.reference_machine.short_name})' in text
    assert 'Pi equivalent' in text
    fields = {key.strip(): value for key, value in (
        line.split(' : ', 1) for line in text.split('Samples:\n')[0].splitlines()
    )}
    for name in ('Reason', 'Score', 'Pi equivalent', 'Variation percent'):
        assert fields[name] == '—'
    assert text.endswith('Samples:\n  —\n')
    for nested_metadata in ('reference_machine', 'reference_run', 'ReferenceMachine(', 'ReferenceRun(',
                            'started_at_unix_seconds', 'start_temperature_c', 'warmup_seconds=1248'):
        assert nested_metadata not in text


def test_redirected_result_is_flushed_before_the_next_benchmark_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    class Output(io.StringIO):
        published = ''

        def flush(self) -> None:
            self.published = self.getvalue()

    output = Output()
    monkeypatch.setattr(cli.sys, 'stdout', output)

    def execute(_self: BenchmarkRunner, name: str, **_kwargs: object) -> BenchmarkResult:
        if name == 'multi_core':
            assert 'single_core' in output.published
            assert 'Pi equivalent' in output.published
        return BenchmarkResult(name, status='completed', score=1, pi_equivalent=1)

    monkeypatch.setattr(BenchmarkRunner, 'run', execute)
    mock_suite(monkeypatch)
    assert cli.main(['--warmup=0', '--duration=.03']) == 0
    assert 'multi_core' in output.published


@pytest.mark.parametrize('columns', [1, 8, 20, 26, 27, 30, 31, 32, 40, 80, 120])
def test_terminal_progress_fits_and_erases_previous_longer_phases(
    monkeypatch: pytest.MonkeyPatch, columns: int,
) -> None:
    """Keep benchmark context when it fits and shorten to an intact phase when needed.

    Boundary widths reject partial benchmark names and needless loss of context;
    All widths must avoid wrapping, report each actual percentage, and erase
    the full preceding frame rather than merely emitting some whitespace.
    """
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    terminal = Terminal()
    monkeypatch.setattr(cli.sys, 'stdout', terminal)
    monkeypatch.setattr(cli.shutil, 'get_terminal_size', lambda: os.terminal_size((columns, 24)))

    def execute(_self: BenchmarkRunner, benchmark: str, *,
                on_progress: Callable[[Progress], None], **_kwargs: object) -> BenchmarkResult:
        for phase, fraction in [('warmup', 0), ('measurement', 0.5), ('completed', 1)]:
            on_progress(Progress(benchmark, phase, 1, fraction, 0, 1, 8))
        return BenchmarkResult(benchmark, status='completed', score=1, pi_equivalent=1)

    monkeypatch.setattr(BenchmarkRunner, 'run', execute)
    mock_suite(monkeypatch)
    assert cli.main(['--bench', 'single_core']) == 0
    progress, result = terminal.getvalue().split('Benchmark', 1)
    fragments = [part for part in progress.split('\r') if part]
    assert len(fragments) == 4
    assert all(len(part) <= max(1, columns - 1) for part in fragments)
    assert fragments[-1].isspace()
    assert len(fragments[-1]) == len(fragments[-2].rstrip())
    limit = max(1, columns - 1)
    for fragment, (phase, fraction) in zip(fragments, [('warmup', 0), ('measurement', .5), ('completed', 1)]):
        percentage = f'{fraction * 100:5.1f}%'
        assert fragment.rstrip().endswith(percentage[-limit:].strip())
        if len(f'single_core: {phase} {percentage}') <= limit:
            assert fragment.startswith('single_core: ' + phase)
        elif len(f'{phase} {percentage}') <= limit:
            assert fragment.startswith(phase + ' ')
    if columns >= 20:
        assert 'measurement' in progress
        assert '100.0%' in progress
    assert 'Pi equivalent' in result


def test_terminal_shrink_before_progress_cleanup_does_not_wrap(monkeypatch: pytest.MonkeyPatch) -> None:
    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    terminal = Terminal()
    columns = 80
    monkeypatch.setattr(cli.sys, 'stdout', terminal)
    monkeypatch.setattr(cli.shutil, 'get_terminal_size', lambda: os.terminal_size((columns, 24)))

    def execute(_self: BenchmarkRunner, benchmark: str, *,
                on_progress: Callable[[Progress], None], **_kwargs: object) -> BenchmarkResult:
        nonlocal columns
        on_progress(Progress(benchmark, 'completed', 1, 1, 1, 1, 8))
        columns = 10  # A resize can happen after the final callback, before cleanup.
        return BenchmarkResult(benchmark, status='completed', score=1, pi_equivalent=1)

    monkeypatch.setattr(BenchmarkRunner, 'run', execute)
    mock_suite(monkeypatch)
    assert cli.main(['--bench=single_core']) == 0
    progress = terminal.getvalue().split('Benchmark', 1)[0]
    frames = [part for part in progress.split('\r') if part]
    assert frames[-1].isspace()
    assert len(frames[-1]) <= columns - 1


def test_persistent_terminal_write_failure_is_reported_without_escaping(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    class DisconnectedTerminal(io.StringIO):
        writes = 0

        def isatty(self) -> bool:
            return True

        def write(self, text: str) -> int:
            self.writes += 1
            if self.writes > 1:
                raise OSError('terminal disconnected')
            return super().write(text)

    terminal = DisconnectedTerminal()
    monkeypatch.setattr(cli.sys, 'stdout', terminal)
    assert cli.main(['--bench=single_core', '--warmup=0', '--duration=.03']) == 1
    assert terminal.writes > 1
    assert 'terminal disconnected' in capsys.readouterr().err


@pytest.mark.parametrize('before_first_frame', [False, True])
def test_progress_reports_a_terminal_disconnect_even_when_isatty_becomes_false(
    monkeypatch: pytest.MonkeyPatch, before_first_frame: bool,
) -> None:
    class Terminal(io.StringIO):
        connected = True

        def isatty(self) -> bool:
            return self.connected

        def write(self, text: str) -> int:
            if not self.connected:
                raise OSError('terminal disconnected')
            return super().write(text)

    terminal = Terminal()
    monkeypatch.setattr(cli.sys, 'stdout', terminal)
    progress = cli._Progress()
    frame = Progress('single_core', 'measurement', 1, 0.5, 1, 2, 8)
    if not before_first_frame:
        progress(frame)
    terminal.connected = False
    with pytest.raises(OSError, match='terminal disconnected'):
        progress(frame)


@pytest.mark.skipif(os.name == 'nt', reason='POSIX PTY disconnection')
def test_real_terminal_disconnect_has_execution_failure_exit_without_traceback(
    invocation: Tuple[List[str], Dict[str, str]],
) -> None:
    import pty  # noqa: PLC0415
    import select  # noqa: PLC0415
    import time  # noqa: PLC0415

    command, environment = invocation
    master, slave = pty.openpty()
    process = subprocess.Popen([*command, '--bench=single_core', '--warmup=0', '--duration=20'],
                               env=environment, stdout=slave, stderr=subprocess.PIPE, encoding='utf-8')
    os.close(slave)
    try:
        observed = b''
        deadline = time.monotonic() + CLI_PROCESS_TIMEOUT
        while b'\rsingle_core: measurement' not in observed and time.monotonic() < deadline:
            readable, _writeable, _errors = select.select([master], [], [], 0.1)
            if readable:
                observed += os.read(master, 4096)
        assert b'\rsingle_core: measurement' in observed
        os.close(master)
        master = -1
        _output, errors = process.communicate(timeout=5)
        assert process.returncode == 1, errors
        assert errors
        assert 'Traceback' not in errors
        assert 'Exception ignored' not in errors
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        if master >= 0:
            os.close(master)


def test_interrupt_during_final_render_is_quiet_and_restores_signal_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = signal.getsignal(signal.SIGINT)
    monkeypatch.setattr(BenchmarkRunner, 'run', lambda _self, name, **_kwargs:
                        BenchmarkResult(name, status='completed', score=1))

    def interrupt(_result: BenchmarkResult, _stream: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, 'render', interrupt)
    assert cli.main(['--bench', 'single_core']) == 130
    assert signal.getsignal(signal.SIGINT) is previous


@pytest.mark.parametrize('destination', ['stdout', 'stderr', 'merged'])
def test_closed_output_pipe_exits_without_traceback_or_shutdown_warning(
    invocation: Tuple[List[str], Dict[str, str]], destination: str,
) -> None:
    command, environment = invocation
    reader, writer = os.pipe()
    os.close(reader)
    try:
        option = '--help' if destination == 'stdout' else '--unknown'
        result = subprocess.run([*command, option], env=environment,
                                stdout=writer if destination != 'stderr' else subprocess.PIPE,
                                stderr=writer if destination == 'stderr' else (
                                    subprocess.STDOUT if destination == 'merged' else subprocess.PIPE
                                ), check=False, timeout=CLI_PROCESS_TIMEOUT)
    finally:
        os.close(writer)
    assert result.returncode == 1
    assert not result.stdout
    # Windows reports a closed anonymous pipe as EINVAL rather than EPIPE.
    # Its diagnostic is valid; neither platform may print a traceback or fail
    # a second time while flushing during interpreter shutdown.
    if os.name == 'nt' and destination == 'stdout':
        assert result.stderr == b'benchset: error: [Errno 22] Invalid argument\r\n'
    else:
        assert not result.stderr


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file descriptor inheritance')
@pytest.mark.parametrize(('closed', 'arguments', 'status'), [
    ((1,), ['--version'], 1), ((1, 2), ['--version'], 1),
    ((2,), ['--version'], 0), ((2,), ['--help'], 0),
    ((2,), ['--bench=single_core', '--warmup=0', '--duration=.03'], 0),
    ((2,), ['--duration=-1'], 2), ((2,), ['--duration=1e-12'], 1),
])
def test_closed_standard_descriptors_do_not_crash(
    invocation: Tuple[List[str], Dict[str, str]], closed: Tuple[int, ...],
    arguments: List[str], status: int,
) -> None:
    command, environment = invocation

    # Establish missing streams after interpreter startup: free-threaded
    # runtimes may use an initially closed descriptor during initialization.
    # Exercise each entry point with real closed descriptors and Python's None
    # representation, independently of those interpreter implementation details.
    completed_fixture = closed == (2,) and arguments[0].startswith('--bench=')
    program = r'''
import os
import runpy
import sys
closed, entrypoint, completed = sys.argv[1:4]
sys.argv = ['benchset', *sys.argv[4:]]
for descriptor in map(int, closed.split(',')):
    os.close(descriptor)
    if descriptor == 1:
        sys.stdout = None
    elif descriptor == 2:
        sys.stderr = None
if completed == 'True':
    from benchset import BenchmarkResult, BenchmarkRunner
    def completed_result(_self, name, *, warmup_seconds, measurement_seconds, **_options):
        return BenchmarkResult(name, status='completed', score=2000, pi_equivalent=1,
                               warmup_seconds=warmup_seconds, measurement_seconds=measurement_seconds)
    BenchmarkRunner.run = completed_result
if entrypoint == 'module':
    runpy.run_module('benchset', run_name='__main__', alter_sys=True)
else:
    runpy.run_path(entrypoint, run_name='__main__')
'''
    command = [sys.executable, '-c', program, ','.join(map(str, closed)),
               'module' if len(command) > 1 else command[0], str(completed_fixture)]
    result = subprocess.run([*command, *arguments], env=environment, capture_output=True,
                            encoding='utf-8', check=False, timeout=CLI_PROCESS_TIMEOUT)
    assert result.returncode == status, (result.returncode, result.stdout, result.stderr)
    assert 'Traceback' not in result.stderr
    assert 'Exception ignored' not in result.stderr
    if 1 in closed and 2 not in closed:
        assert 'standard output' in result.stderr
    if closed == (2,) and arguments == ['--version']:
        assert result.stdout == __version__ + '\n'
    if completed_fixture:
        assert 'single_core' in result.stdout
        assert 'completed' in result.stdout
        assert '1 \u00d7 pi' in result.stdout
        assert not result.stderr


@pytest.mark.parametrize('arguments', [['--duration=-1'], ['--unknown']])
def test_missing_stderr_preserves_argument_error_status_with_legacy_argparse(
    monkeypatch: pytest.MonkeyPatch, arguments: List[str],
) -> None:
    def legacy_print_message(_self: argparse.ArgumentParser, message: str, file: Optional[TextIO] = None) -> None:
        if message:
            if file is None:
                file = sys.stderr
            file.write(message)

    monkeypatch.setattr(argparse.ArgumentParser, '_print_message', legacy_print_message)
    monkeypatch.setattr(cli.sys, 'stderr', None)
    assert cli.main(arguments) == 2


@pytest.mark.parametrize('missing_stderr', [False, True])
def test_missing_stdout_is_a_handled_error_even_without_stderr(
    monkeypatch: pytest.MonkeyPatch, missing_stderr: bool,
) -> None:
    errors = io.StringIO()
    monkeypatch.setattr(cli.sys, 'stdout', None)
    monkeypatch.setattr(cli.sys, 'stderr', None if missing_stderr else errors)
    assert cli.main(['--version']) == 1
    assert errors.getvalue() == ('' if missing_stderr else 'benchset: error: standard output is unavailable\n')


@pytest.mark.parametrize(('status', 'expected'), [('failed', 1), ('cancelled', 130)])
def test_missing_stderr_preserves_unsuccessful_benchmark_exit_status(
    monkeypatch: pytest.MonkeyPatch, status: str, expected: int,
) -> None:
    calls: List[str] = []

    def run(_runner: BenchmarkRunner, name: str, **_options: object) -> BenchmarkResult:
        calls.append(name)
        return BenchmarkResult(name, status=status)

    output = io.StringIO()
    monkeypatch.setattr(BenchmarkRunner, 'run', run)
    mock_suite(monkeypatch)
    monkeypatch.setattr(cli.sys, 'stdout', output)
    monkeypatch.setattr(cli.sys, 'stderr', None)
    assert cli.main(['--warmup=0', '--duration=.03']) == expected
    assert calls == ['single_core']
    assert not output.getvalue()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX file size limit')
@pytest.mark.parametrize('destination', ['stdout', 'stderr', 'merged'])
def test_file_output_failure_cannot_crash_error_reporting(
    tmp_path: Path, destination: str,
) -> None:
    environment = dict(os.environ)
    # The subprocess cannot write coverage files under this limit, either.
    environment.pop('COVERAGE_PROCESS_START', None)
    environment.pop('COVERAGE_FILE', None)

    # Import first: dependency initialization may itself need temporary files.
    # The failure under test is writing results/diagnostics after startup.
    code = '''
import resource
import signal
import sys
from benchset.cli import main
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
raise SystemExit(main(sys.argv[1:]))
'''

    with (tmp_path / 'full-output').open('wb') as sink:
        result = subprocess.run([sys.executable, '-c', code,
                                 '--unknown' if destination == 'stderr' else '--version'],
                                env=environment, stdout=sink if destination != 'stderr' else subprocess.PIPE,
                                stderr=sink if destination != 'stdout' else subprocess.PIPE,
                                text=True, check=False, timeout=CLI_PROCESS_TIMEOUT)
    assert result.returncode == 1
    assert 'Traceback' not in (result.stderr or '')
    assert 'Exception ignored' not in (result.stderr or '')


def test_error_report_write_failure_does_not_escape(monkeypatch: pytest.MonkeyPatch) -> None:
    class Unavailable(io.StringIO):
        def write(self, _text: str) -> int:
            raise OSError('destination is unavailable')

    def fail(_argv: Optional[List[str]]) -> int:
        raise OSError('output failed')

    monkeypatch.setattr(cli, '_main', fail)
    monkeypatch.setattr(cli.sys, 'stderr', Unavailable())
    assert cli.main([]) == 1


def test_missing_stdout_still_redirects_a_broken_stderr_at_shutdown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Broken(io.StringIO):
        def flush(self) -> None:
            raise OSError('destination is unavailable')

        def fileno(self) -> int:
            return 42

    redirects: List[int] = []
    monkeypatch.setattr(cli.sys, 'stdout', None)
    monkeypatch.setattr(cli.sys, 'stderr', Broken())
    monkeypatch.setattr(cli.os, 'dup2', lambda _source, target: redirects.append(target))
    assert cli.main([]) == 1
    assert redirects == [42]


@pytest.mark.skipif(os.name == 'nt', reason='POSIX terminal signals; Windows cancellation has direct tests')
@pytest.mark.parametrize('phase', ['warmup', 'measurement'])
@pytest.mark.parametrize(('benchmark', 'unit'), [
    (None, 'iterations/s'), ('memory_bandwidth', 'GB/s'), ('memory_latency', 'ns/access'),
])
def test_real_ctrl_c_cancels_each_phase_and_stops_the_suite(
    invocation: Tuple[List[str], Dict[str, str]], phase: str, benchmark: Optional[str], unit: str,
) -> None:
    """Real terminal progress remains cancellable in either active phase.

    Keep the five-second cancellation bound. A timeout requests a fatal Python
    stack dump from the disposable child, exposing a blocked I/O or cleanup
    thread instead of reporting an opaque process timeout on shared runners.
    """
    import pty  # noqa: PLC0415
    import select  # noqa: PLC0415
    import time  # noqa: PLC0415

    command, environment = invocation
    environment = dict(environment, PYTHONFAULTHANDLER='1')
    master, slave = pty.openpty()
    selection = ['--bench', benchmark] if benchmark is not None else []
    process = subprocess.Popen([*command, *selection, '--warmup', '20' if phase == 'warmup' else '0',
                                '--duration', '20'], env=environment, stdout=slave,
                               stderr=subprocess.PIPE, encoding='utf-8')
    os.close(slave)
    try:
        observed = b''
        deadline = time.monotonic() + CLI_PROCESS_TIMEOUT
        while phase.encode() not in observed and time.monotonic() < deadline:
            readable, _writeable, _errors = select.select([master], [], [], 0.1)
            if readable:
                observed += os.read(master, 4096)
        assert phase.encode() in observed
        process.send_signal(signal.SIGINT)
        try:
            _output, errors = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.send_signal(signal.SIGABRT)
            _output, diagnostic = process.communicate(timeout=5)
            pytest.fail('CLI did not finish cancellation within five seconds:\n' + diagnostic)
        assert process.returncode == 130
        assert 'Traceback' not in errors
        fields, _samples = errors.split('Samples:\n')
        values = {key.strip(): value for key, value in (line.split(' : ', 1) for line in fields.splitlines())}
        assert values['Benchmark'] == (benchmark or 'single_core')
        assert values['Status'] == values['Reason'] == 'cancelled'
        assert values['Score'] == values['Pi equivalent'] == '—'
        assert values['Unit'] == unit
        if benchmark is None:
            assert 'multi_core' not in errors
            assert 'Full Pi equivalent : —' in errors
        else:
            assert 'Full Pi equivalent' not in errors
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        os.close(master)
