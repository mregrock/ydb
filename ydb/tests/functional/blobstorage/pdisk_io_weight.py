import requests

from ydb.core.protos import msgbus_pb2
from ydb.tests.library.common.types import Erasure
from ydb.tests.library.harness.kikimr_config import KikimrConfigGenerator


POOL = "io-weight"


def cluster_config(**kwargs):
    return KikimrConfigGenerator(
        erasure=Erasure.NONE, nodes=1, static_pdisk_size=64 << 30,
        dynamic_pdisks=[{"disk_size": 64 << 30, "user_kind": 1}],
        dynamic_pdisks_config={"expected_slot_count": 9},
        dynamic_storage_pools=[dict(name=POOL, kind="hdd", pdisk_user_kind=1, num_groups=8)],
        **kwargs,
    )


def configure(cluster, request):
    response = cluster.client.send(request, "BlobStorageConfig").BlobStorageConfigResponse
    assert response.Success and all(item.Success for item in response.Status), response


def groups_on_disk(cluster, pool_id, count):
    config = cluster.client.query_base_config().BaseConfig
    groups = sorted((g for g in config.Group if g.StoragePoolId == pool_id), key=lambda g: g.GroupId)
    assert len(groups) == count
    assert all(len(g.VSlotId) == 1 for g in groups)
    placement = {(g.VSlotId[0].NodeId, g.VSlotId[0].PDiskId) for g in groups}
    assert len(placement) == 1, placement
    return [g.GroupId for g in groups], placement.pop()[1]


def add_ninth_group(cluster, pool, full, pdisk):
    pool.NumGroups = 9
    request = msgbus_pb2.TBlobStorageConfigRequest(Domain=1)
    request.Request.Command.add().DefineStoragePool.CopyFrom(pool)
    configure(cluster, request)
    groups, same_pdisk = groups_on_disk(cluster, pool.StoragePoolId, 9)
    assert same_pdisk == pdisk and set(full) <= set(groups)
    ninth, = set(groups) - set(full)
    return groups, (full[-1], ninth)


def set_weights(cluster, groups, weight):
    config = cluster.client.query_base_config().BaseConfig
    generations = {g.GroupId: g.GroupGeneration for g in config.Group}
    request = msgbus_pb2.TBlobStorageConfigRequest(Domain=1)
    for group in groups:
        command = request.Request.Command.add().SetGroupIoWeight
        command.GroupId = group
        command.ExpectedGroupGeneration = generations[group]
        command.WeightPerMille = weight
    configure(cluster, request)


def expected_disk_time(weights):
    # VDisk publishes its effective nanoseconds per second after PDisk CheckSpace.
    total = sum(weights.values())
    return {group: 1_000_000_000 * weight // total for group, weight in weights.items()}


def sensors(url, service):
    response = requests.get(f"{url}/counters/counters={service}/json", timeout=15)
    response.raise_for_status()
    return response.json()["sensors"]
