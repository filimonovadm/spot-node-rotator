"""Prometheus metrics."""

from prometheus_client import Counter, Gauge

ROTATIONS = Counter(
    'spot_node_rotator_rotations', 'Nodes that the rotator started to empty')
EVICTIONS = Counter(
    'spot_node_rotator_evictions', 'Eviction requests', ['result'])
DRAINING_NODES = Gauge(
    'spot_node_rotator_draining_nodes', 'Nodes being emptied or already empty')
OLDEST_NODE_AGE = Gauge(
    'spot_node_rotator_oldest_node_age_seconds', 'Age of the oldest spot node')
LAST_SUCCESS = Gauge(
    'spot_node_rotator_last_success_timestamp_seconds',
    'Last loop without errors',
)
