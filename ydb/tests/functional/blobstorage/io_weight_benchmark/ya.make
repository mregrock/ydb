PY3TEST()

TAG(ya:manual)
SIZE(LARGE)
REQUIREMENTS(cpu:2)
INCLUDE(${ARCADIA_ROOT}/ydb/tests/harness_dep.inc)

SRCDIR(ydb/tests/functional/blobstorage)
PY_SRCS(TOP_LEVEL pdisk_io_weight.py)
TEST_SRCS(test_pdisk_io_weight_performance.py)

PEERDIR(
    ydb/tests/library
    ydb/tests/library/clients
)

END()
