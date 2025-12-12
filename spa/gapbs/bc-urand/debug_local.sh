#!/bin/bash
# Resolve Paths
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SPA_DIR=$(cd "$SCRIPT_DIR/../.." && pwd)
source "$SPA_DIR/config.sh"

PERF="$SPA_DIR/linux/tools/perf/perf"
GAPBS_DIR="/mnt/sda4/gapbs"
GAPBS_GRAPH_DIR="/mnt/sda4/gapbs/benchmark/graphs"
CMD="${GAPBS_DIR}/bc -f ${GAPBS_GRAPH_DIR}/urand.sg -i4 -n1"
EVENTS="instructions,cycles"

echo "Running Local Debug..."
check_cxl_conf

# Flush
echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null
numactl --membind 0 -- /usr/bin/vmtouch -f -t ${GAPBS_GRAPH_DIR}/urand.sg -m 64G
sleep 5

# Run
sudo numactl --cpunodebind 0 --membind 0 \
    $PERF stat -e $EVENTS \
    -- $CMD
