import json
import math
import statistics
import tempfile
import time
from pathlib import Path

import requests
import yatest.common

from ydb.core.protos import msgbus_pb2
from ydb.tests.library.common.types import Erasure
from ydb.tests.library.common.wait_for import retry_assertions
from ydb.tests.library.harness.kikimr_config import KikimrConfigGenerator
from ydb.tests.library.harness.kikimr_runner import KiKiMR


POOL = "io-weight"
MIB = 1 << 20
WINDOW_SECONDS = 90
MAX_CONTROL_P99_RATIO = 1.25
HANDLES = ("GetFast", "PutUserData")
PDISK_LATENCIES = ("deviceReadDurationMs", "deviceWriteDurationMs", "getResponseHullOnlineRtMs", "logresponseMs")


def configure(cluster, commands):
    request = msgbus_pb2.TBlobStorageConfigRequest(Domain=1)
    for name, value in commands:
        command = getattr(request.Request.Command.add(), name)
        if isinstance(value, dict):
            for field, number in value.items():
                setattr(command, field, number)
        else:
            command.CopyFrom(value)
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


def start_load(url, group, blob_size):
    # Keep read targets independent of write rate. All reads, including 64 KiB
    # range reads, hit an immutable set of large blobs stored in PDisk chunks.
    tablet = 10_000_000_000 + 2 * group
    seed_size = max(MIB, blob_size)
    config = f"""StorageLoad {{
        Tablets {{
            Tablets {{ TabletId: {tablet} Channel: 0 GroupId: {group} }}
            PutHandleClass: UserData
            WriteSizes {{ Weight: 1 Min: {blob_size} Max: {blob_size} }}
            WriteIntervals {{ Weight: 1 Uniform {{ MinUs: 0 MaxUs: 0 }} }}
            MaxInFlightWriteRequests: 8
            FlushIntervals {{ Weight: 1 Uniform {{ MinMs: 2000 MaxMs: 2000 }} }}
        }}
        Tablets {{
            Tablets {{ TabletId: {tablet + 1} Channel: 0 GroupId: {group} }}
            InitialAllocation {{ BlobsNumber: 64 MaxWritesInFlight: 4 PutHandleClass: UserData
                BlobSizes {{ Weight: 1 Min: {seed_size} Max: {seed_size} }} }}
            GetHandleClass: FastRead
            ReadSizes {{ Weight: 1 Min: {blob_size} Max: {blob_size} }}
            ReadIntervals {{ Weight: 1 Uniform {{ MinUs: 0 MaxUs: 0 }} }}
            MaxInFlightReadRequests: 8
            FlushIntervals {{ Weight: 1 Uniform {{ MinMs: 3600000 MaxMs: 3600000 }} }}
        }}
    }}"""
    response = requests.post(url + "/actors/load", data={"config": config},
                             headers={"Content-Type": "application/x-protobuf-text"}, timeout=30)
    response.raise_for_status()
    assert response.json()["status"] == "ok", response.text


def sensors(url, service):
    response = requests.get(f"{url}/counters/counters={service}/json", timeout=15)
    response.raise_for_status()
    return response.json()["sensors"]


def snapshot(url, pdisk, groups):
    disks = {g: {} for g in groups}
    for metric in sensors(url, "vdisks"):
        labels = metric["labels"]
        group = int(labels.get("group", "0"))
        if group not in disks or int(labels.get("pdisk", "0")) != pdisk:
            continue
        name = labels.get("sensor")
        handle = labels.get("handleclass")
        if handle in HANDLES and name in ("requestBytes", "LatencyMs"):
            disks[group][handle, name] = metric["hist"] if name == "LatencyMs" else metric["value"]
        elif name in ("DiskTimeAvailableCtr", "LsmCompactionBytesWritten"):
            disks[group][name] = metric["value"]
    device = {}
    for metric in sensors(url, "pdisks"):
        labels = metric["labels"]
        if int(labels.get("pdisk", 0)) != pdisk:
            continue
        name = labels.get("sensor")
        if name == "ScheduledCostNs":
            group = int(labels["group"])
            if group in disks:
                disks[group][name] = metric["value"]
        elif name in ("PDiskThreadCPU", "DeviceBytesRead", "DeviceBytesWritten"):
            device[name] = metric["value"]
        elif name in PDISK_LATENCIES:
            device[name] = metric["hist"]
    return time.monotonic(), device, disks


def latency(before, after):
    assert before["bounds"] == after["bounds"]
    counts = [end - start for start, end in zip(before["buckets"], after["buckets"])]
    counts.append(after.get("inf", 0) - before.get("inf", 0))
    total = sum(counts)
    assert total > 0 and min(counts) >= 0, (total, counts)
    result = {"completions": total}
    bounds = after["bounds"]
    for percentile in (99, 99.9):
        target = math.ceil(total * percentile / 100)
        seen = 0
        for lower, upper, count in zip([0] + bounds, bounds + [math.inf], counts):
            seen += count
            if seen >= target:
                assert math.isfinite(upper), (percentile, counts)
                result[f"p{percentile}_lower_ms"] = lower
                result[f"p{percentile}_ms"] = upper
                break
    return result


def measure(url, pdisk, weights, blob_size, warmup_seconds=8):
    def ready():
        _, _, disks = snapshot(url, pdisk, weights)
        for group, weight in weights.items():
            disk = disks[group]
            assert all(disk.get((handle, "requestBytes"), 0) > 0 for handle in HANDLES), group
            if blob_size == 64 << 10:
                # Include steady-state Fresh compaction in the small-write workload.
                assert disk.get("LsmCompactionBytesWritten", 0) >= 96 * MIB, group
            # CheckSpace reports the weight after the scheduler applies it.
            assert disk.get("DiskTimeAvailableCtr", 0) > 0, group
            reference = next(iter(disks))
            assert abs(disk["DiskTimeAvailableCtr"] * weights[reference]
                       - disks[reference]["DiskTimeAvailableCtr"] * weight) <= 1000

    retry_assertions(ready, timeout_seconds=90)
    time.sleep(warmup_seconds)
    start, device_before, before = snapshot(url, pdisk, weights)
    time.sleep(WINDOW_SECONDS)
    end, device_after, after = snapshot(url, pdisk, weights)
    elapsed = end - start

    def device_rate(counter):
        return (device_after[counter] - device_before[counter]) / elapsed

    result = {
        "seconds": elapsed,
        "pdisk_cpu_pct": device_rate("PDiskThreadCPU") / 10000,
        "device_read_mib_s": device_rate("DeviceBytesRead") / MIB,
        "device_write_mib_s": device_rate("DeviceBytesWritten") / MIB,
        "pdisk_latency": {name: latency(device_before[name], device_after[name]) for name in PDISK_LATENCIES
                          if name in device_before and name in device_after and device_before[name] != device_after[name]},
        "groups": {},
    }
    for group in weights:
        row = {"scheduled_cost_ns": after[group]["ScheduledCostNs"] - before[group]["ScheduledCostNs"]}
        for handle in HANDLES:
            byte_delta = after[group][handle, "requestBytes"] - before[group][handle, "requestBytes"]
            assert byte_delta > 0, (group, handle)
            row[handle] = dict(mib_s=byte_delta / elapsed / MIB, **latency(
                before[group][handle, "LatencyMs"], after[group][handle, "LatencyMs"]))
        row["compaction_mib"] = (after[group]["LsmCompactionBytesWritten"]
                                 - before[group]["LsmCompactionBytesWritten"]) / MIB
        result["groups"][group] = row
    return result


def test_two_half_vdisks(monkeypatch):
    monkeypatch.setenv("YDB_USE_IN_MEMORY_PDISKS", "false")
    monkeypatch.delenv("YDB_PDISKS_DIRECTORY", raising=False)
    report = {}
    with tempfile.TemporaryDirectory() as disks:
        cfg = KikimrConfigGenerator(erasure=Erasure.NONE, nodes=1, use_in_memory_pdisks=False,
                                    pdisk_store_path=disks, static_pdisk_size=64 << 30,
                                    dynamic_pdisks=[{"disk_size": 64 << 30, "user_kind": 1}],
                                    dynamic_pdisks_config={"expected_slot_count": 9},
                                    dynamic_storage_pools=[dict(name=POOL, kind="hdd", pdisk_user_kind=1, num_groups=8)])
        # Apply the configured gate policy throughout the three measurement windows.
        scheduler = yatest.common.get_param("io_weight_baseline_scheduler", "noop")
        assert scheduler in ("noop", "forseti")
        cfg.yaml_config.setdefault("immediate_controls_config", {})["pdisk_controls"] = {
            "use_noop_scheduler_hdd": int(scheduler == "noop")
        }
        # Two buckets per 25% in the measured tail range. Use integer milliseconds
        # so the boundaries survive serialization and two steps span at least 25%.
        tail_bounds = [3200, round(3200 / math.sqrt(MAX_CONTROL_P99_RATIO))]
        while len(tail_bounds) < 45:
            tail_bounds.append(math.floor(tail_bounds[-2] / MAX_CONTROL_P99_RATIO))
        cfg.yaml_config.setdefault("metrics_config", {})["common_latency_hist_bounds"] = {
            "rot": [4, 12, *reversed(tail_bounds), 5000, 10000, 60000]
        }
        cluster = KiKiMR(cfg)
        try:
            cluster.start()
            node = cluster.nodes[1]
            url = f"http://{node.host}:{node.mon_port}"
            pool, = [p for p in cluster.client.read_storage_pools() if p.Name == POOL]
            full, pdisk = groups_on_disk(cluster, pool.StoragePoolId, 8)
            blob_size = int(yatest.common.get_param("io_weight_blob_size", MIB))
            for group in full:
                start_load(url, group, blob_size)
            report["baseline"] = measure(url, pdisk, dict.fromkeys(full, 1000), blob_size, warmup_seconds=30)

            pool.NumGroups = 9
            configure(cluster, [("DefineStoragePool", pool)])
            all_groups, same_pdisk = groups_on_disk(cluster, pool.StoragePoolId, 9)
            assert same_pdisk == pdisk and set(full) <= set(all_groups)
            ninth, = set(all_groups) - set(full)
            halves = (full[-1], ninth)

            def set_weights(weight):
                config = cluster.client.query_base_config().BaseConfig
                configure(cluster, [("SetGroupIoWeight", dict(GroupId=g.GroupId, ExpectedGroupGeneration=g.GroupGeneration,
                                                               WeightPerMille=weight)) for g in config.Group if g.GroupId in halves])

            set_weights(500)
            start_load(url, ninth, blob_size)
            report["split"] = measure(url, pdisk, {g: 500 if g in halves else 1000 for g in all_groups}, blob_size)
            set_weights(1000)
            report["rollback"] = measure(url, pdisk, dict.fromkeys(all_groups, 1000), blob_size)
        finally:
            Path(yatest.common.test_output_path("io-weight.json")).write_text(json.dumps(report, indent=2))
            cluster.stop()

    # Each control retains its service and tail latency when one competing stream
    # is split. Compare both half streams separately, so one cannot starve the other.
    deviations = []
    baseline_rows = report["baseline"]["groups"]
    split_rows = report["split"]["groups"]
    for handle in HANDLES:
        control_ratios = {
            g: split_rows[g][handle]["mib_s"] / baseline_rows[g][handle]["mib_s"]
            for g in full[:-1]
        }
        # The weight is relative to competing I/O. Correct for a common change
        # in device speed while retaining the absolute throughput and latency
        # checks for every control. One unusual control cannot move the median.
        speed_change = statistics.median(control_ratios.values())
        for group, throughput_ratio in control_ratios.items():
            baseline = baseline_rows[group][handle]
            split = split_rows[group][handle]
            if throughput_ratio < 0.75 or not 0.75 <= throughput_ratio / speed_change <= 1.25:
                deviations.append(f"{group} {handle} control throughput ratio {throughput_ratio:.2f}"
                                  f" (control median {speed_change:.2f})")
            # A histogram places each percentile in (lower, upper]. Only report
            # a regression if even the closest possible values exceed the limit.
            for percentile, limit in (("p99", MAX_CONTROL_P99_RATIO * baseline["p99_ms"]),
                                      ("p99.9", max(1000, 2 * baseline["p99.9_ms"]))):
                lower, upper = percentile + "_lower_ms", percentile + "_ms"
                if split[lower] >= limit:
                    deviations.append(f"{group} {handle} control {percentile} "
                                      f"({baseline[lower]}, {baseline[upper]}] -> ({split[lower]}, {split[upper]}] ms")
        reference = baseline_rows[full[-1]][handle]["mib_s"] * speed_change
        for group in halves:
            fraction = split_rows[group][handle]["mib_s"] / reference
            if not 0.375 <= fraction <= 0.625:
                deviations.append(f"{group} {handle} half throughput ratio {fraction:.2f}")
    for phase in report.values():
        client_reads = sum(row["GetFast"]["mib_s"] for row in phase["groups"].values())
        assert phase["device_read_mib_s"] >= 0.75 * client_reads, phase
    for phase, target_weight in (("split", 0.5), ("rollback", 1.0)):
        rows = report[phase]["groups"]
        full_cost = sum(rows[g]["scheduled_cost_ns"] for g in full[:-1]) / len(full[:-1])
        assert full_cost > 0
        for group in halves:
            fraction = rows[group]["scheduled_cost_ns"] / full_cost
            if not 0.75 * target_weight <= fraction <= 1.25 * target_weight:
                deviations.append(f"{group} {phase} PDisk service ratio {fraction:.2f}")
    assert not deviations, "\n".join(deviations)
