"""Shows a service that leaves its spot node while it gets requests.

Run: make demo
"""

import tempfile
import time
from pathlib import Path
from typing import Any

from stand import (
    Cluster,
    prepare,
    requests,
    rotator_log,
    start_rotation,
    temporary_cluster,
)

BOLD, DIM, RED, GREEN, YELLOW, END = (
    f'\033[{code}m' for code in (1, 2, 31, 32, 33, 0)
)
APPS = {'web': 'web', 'batch': 'batch job', 'kube-dns': 'cluster DNS'}
WIDTH = 34


def pod_state(pod: dict[str, Any]) -> tuple[str, str]:
    if 'deletionTimestamp' in pod['metadata']:
        return YELLOW, 'leaving'
    conditions = pod['status'].get('conditions', [])
    if any(c['type'] == 'Ready' and c['status'] == 'True' for c in conditions):
        return GREEN, 'ready'
    return YELLOW, 'starting'


def draw(cluster: Cluster, start: tuple[int, int], label: str) -> bool:
    """Draw one frame. Return True when the service has moved."""
    columns: tuple[list[tuple[str, str]], list[tuple[str, str]]] = ([], [])
    web_left = web_ready = 0
    for pod in cluster.items('pods', '-A'):
        labels = pod['metadata'].get('labels', {})
        app = labels.get('app') or labels.get('k8s-app')
        if app not in APPS:
            continue
        color, state = pod_state(pod)
        on_spot = pod['spec'].get('nodeName') == cluster.spot
        columns[0 if on_spot else 1].append((color, f'{APPS[app]}: {state}'))
        if app == 'web':
            web_left += on_spot
            web_ready += state == 'ready' and not on_spot
    [spot] = [
        n
        for n in cluster.items('nodes')
        if n['metadata']['name'] == cluster.spot
    ]
    closed = spot['spec'].get('unschedulable', False)
    ok, failed = (
        now - before
        for now, before in zip(requests(cluster), start, strict=True)
    )

    bad = RED if failed else GREEN
    title = 'SPOT NODE' + (' (closed for new pods)' if closed else '')
    lines = [
        f'{BOLD}{label}{END}',
        '',
        f'{BOLD}{title:<{WIDTH}}OTHER NODES{END}',
    ]
    for row in range(5):
        cells = [
            sorted(c, key=lambda x: x[1])[row] if row < len(c) else ('', '')
            for c in columns
        ]
        lines.append(
            ''.join(
                f'{color}{text:<{WIDTH}}{END}'
                for color, text in cells
            )
        )
    lines += [
        '',
        f'{BOLD}Requests to web:  {GREEN}{ok} ok   {bad}{failed} failed{END}',
        '',
        f'{DIM}rotator log{END}',
    ]
    for line in rotator_log(cluster).splitlines():
        if 'Emptying' in line or 'Evicted' in line:
            text = line.split(' INFO ')[1].split(', it is')[0]
            lines.append('  ' + text.replace(cluster.spot, 'spot node'))
    print('\033[H\033[2J' + '\n'.join(lines), flush=True)
    return web_left == 0 and web_ready == 2


def play(
        cluster: Cluster,
        start: tuple[int, int],
        label: str,
        seconds: float,
) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        draw(cluster, start, label)
        time.sleep(0.2)


def main() -> None:
    print('Creating a small local cluster, about a minute...', flush=True)
    with (
        tempfile.TemporaryDirectory() as directory,
        temporary_cluster(Path(directory)) as cluster,
    ):
        prepare(cluster)
        start = requests(cluster)
        play(
            cluster,
            start,
            '1. The service runs on a spot node and gets requests',
            4,
        )
        start_rotation(cluster)
        label = '2. The node is old: move everything before the cloud stops it'
        deadline = time.monotonic() + 90
        while not draw(cluster, start, label):
            if time.monotonic() > deadline:
                raise SystemExit('The service did not move in 90 seconds')
            time.sleep(0.2)
        play(
            cluster,
            start,
            '3. Done: no failed requests. The job has time to finish',
            6,
        )


if __name__ == '__main__':
    main()
