# VDisk I/O weight benchmark

Run on an idle host with a dedicated filesystem. The benchmark starts a single-node YDB cluster, creates temporary PDisk files and compares three 90-second windows under continuous reads and writes. The first window has eight full-weight VDisks. In the second, seven retain their weights and two have half weight each. In the third, all nine have full weight.

```bash
./ya make --build relwithdebinfo -tA ydb/tests/functional/blobstorage/io_weight_benchmark \
    --test-tag ya:manual --retest \
    --test-param io_weight_pdisk_directory=/mnt/benchmark \
    --test-param io_weight_baseline_scheduler=noop \
    --test-param io_weight_blob_size=1048576
```

Set `io_weight_baseline_scheduler=forseti` to exercise Forseti, or `io_weight_blob_size=65536` to include small writes and compaction. The PDisk directory must exist. If omitted, the harness uses its test temporary directory. The test saves per-group throughput, p99 and p99.9 bounds, scheduled I/O cost and device latency in `io-weight.json`. A control VDisk's p99 fails the check when the measured intervals establish an increase above 25%.
