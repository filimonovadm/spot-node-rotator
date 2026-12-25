"""Command line entry point."""

import argparse
import logging
import signal
import threading
import time
from pathlib import Path

import urllib3
from kubernetes import client, config
from prometheus_client import start_http_server

from spot_node_rotator import metrics
from spot_node_rotator.dry_run import DryRun
from spot_node_rotator.kube import KubeClient
from spot_node_rotator.rotator import Kube, Rotator, Settings

log = logging.getLogger('spot_node_rotator')


def _positive(value: str) -> float:
    number = float(value)
    if not 0 < number < float('inf'):
        raise argparse.ArgumentTypeError('must be a positive number')
    return number


def _count(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError('must be at least 1')
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog='spot-node-rotator', description=__doc__)
    parser.add_argument(
        '--selector',
        default='yandex.cloud/preemptible=true',
        help='spot nodes',
    )
    parser.add_argument('--max-age-hours', type=_positive, default=20.0)
    parser.add_argument(
        '--max-parallel', type=_count, default=1, help='nodes emptied at once')
    parser.add_argument(
        '--drain-timeout', type=_positive, default=900.0, help='seconds')
    parser.add_argument(
        '--interval',
        type=_positive,
        default=30.0,
        help='seconds between loops',
    )
    parser.add_argument('--metrics-port', type=int, default=8080)
    parser.add_argument(
        '--kubeconfig', type=Path, help="default: the pod's service account")
    parser.add_argument(
        '--dry-run', action='store_true', help='only log what would be done')
    args = parser.parse_args(argv)
    if not args.selector.strip():
        parser.error('--selector must not be empty: it would match every node')
    return args


def main() -> None:
    args = parse_args()
    prefix = 'DRY RUN ' if args.dry_run else ''
    logging.basicConfig(
        level=logging.INFO,
        format=f'%(asctime)s %(levelname)s {prefix}%(message)s',
    )
    try:
        kube: Kube = KubeClient.connect(args.kubeconfig, args.selector)
    except (config.ConfigException, OSError) as error:
        raise SystemExit(f'No Kubernetes credentials: {error}') from error
    if args.dry_run:
        kube = DryRun(kube)
    settings = Settings(
        args.max_age_hours * 3600, args.max_parallel, args.drain_timeout)
    rotator = Rotator(kube, settings)

    stop = threading.Event()
    for name in (signal.SIGTERM, signal.SIGINT):
        signal.signal(name, lambda *_: stop.set())
    start_http_server(args.metrics_port)
    log.info('Started: selector %s, %s', args.selector, settings)
    while not stop.is_set():
        try:
            rotator.step(time.time())
            metrics.LAST_SUCCESS.set_to_current_time()
        except (client.ApiException, urllib3.exceptions.HTTPError) as error:
            # Nothing is lost: the state is on the nodes, and the next
            # loop continues.
            log.error('Kubernetes API: %s', str(error).splitlines()[0])
        stop.wait(args.interval)
