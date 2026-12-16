"""Local destinations and evidence paths shared by the benchmark helpers."""
import os
from pathlib import Path
import re


RESULTS = Path(__file__).resolve().parents[2] / 'results'


def evidence_path(value):
    """Confine CLI file access to the run directory selected by the caller."""
    root = Path(os.environ.get('OUT_DIR') or RESULTS)
    path = Path(value)
    if root.is_symlink() or path.is_symlink():
        raise ValueError('Do not use a symlink as an evidence file or output root')
    # A caller may select ../out. Compare canonical paths, including any
    # intermediate links, and only use the resolved destination afterwards.
    root = root.resolve()
    target = path.resolve()
    if root == root.parent or target == root or not target.is_relative_to(root):
        raise ValueError('Expected a file or directory under results/ or the configured OUT_DIR')
    return target


def evidence_file(value):
    path = evidence_path(value)
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise ValueError('Expected a regular, unshared evidence file')
    return path


def report_file(value):
    path = evidence_file(value)
    if path.suffix != '.json':
        raise ValueError('Expected a JSON report')
    return path


def report_args(parser, argv=None, *, required=True):
    parser.add_argument('--output', required=required, help='JSON report under results/ or OUT_DIR')
    args = parser.parse_args(argv)
    if args.output is not None:
        try:
            args.output = report_file(args.output)
        except (OSError, ValueError, RuntimeError) as error:
            parser.error(str(error))
    return args


def local_endpoint(value):
    """Return a literal address so even localhost never needs a DNS lookup."""
    match = re.fullmatch(r'(localhost|127\.0\.0\.1|\[::1\]):([0-9]{1,5})', value)
    if not match or not 1 <= int(match[2]) <= 65535:
        raise ValueError('Expected a loopback host and port')
    return ('::1' if match[1] == '[::1]' else '127.0.0.1'), int(match[2])


def receiver_address(origin):
    if not origin.startswith('http://'):
        raise ValueError('Expected a local HTTP receiver origin')
    return local_endpoint(origin.removeprefix('http://').removesuffix('/'))


def kafka_bootstrap(value):
    host, port = local_endpoint(value)
    return f'[{host}]:{port}' if host == '::1' else f'{host}:{port}'


def kafka_topic(value):
    if not re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,248}', value):
        raise ValueError('Expected a benchmark Kafka topic')
    return value
