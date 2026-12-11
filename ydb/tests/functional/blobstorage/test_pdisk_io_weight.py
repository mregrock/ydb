from pdisk_io_weight import (
    POOL, add_ninth_group, cluster_config, expected_disk_time, groups_on_disk, sensors, set_weights,
)
from ydb.tests.library.common.wait_for import retry_assertions
from ydb.tests.library.harness.kikimr_runner import KiKiMR


def wait_for_shares(url, pdisk, weights):
    expected = expected_disk_time(weights)

    def check():
        actual = {}
        for metric in sensors(url, "vdisks"):
            labels = metric["labels"]
            if labels.get("sensor") == "DiskTimeAvailableCtr" and int(labels.get("pdisk", 0)) == pdisk:
                actual[int(labels["group"])] = metric["value"]
        assert actual == expected

    retry_assertions(check, timeout_seconds=90)


def test_two_half_vdisks(monkeypatch):
    monkeypatch.setenv("YDB_USE_IN_MEMORY_PDISKS", "true")
    cluster = KiKiMR(cluster_config())
    try:
        cluster.start()
        node = cluster.nodes[1]
        url = f"http://{node.host}:{node.mon_port}"
        pool, = [p for p in cluster.client.read_storage_pools() if p.Name == POOL]
        full, pdisk = groups_on_disk(cluster, pool.StoragePoolId, 8)

        wait_for_shares(url, pdisk, dict.fromkeys(full, 1000))
        groups, halves = add_ninth_group(cluster, pool, full, pdisk)
        set_weights(cluster, halves, 500)
        wait_for_shares(url, pdisk, {group: 500 if group in halves else 1000 for group in groups})
        set_weights(cluster, halves, 1000)
        wait_for_shares(url, pdisk, dict.fromkeys(groups, 1000))
    finally:
        cluster.stop()
