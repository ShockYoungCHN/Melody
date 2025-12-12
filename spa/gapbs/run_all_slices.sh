#!/bin/bash

# Resolve Paths
SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SPA_DIR=$(cd "$SCRIPT_DIR/.." && pwd)

# Load Config
source "$SPA_DIR/config.sh"
PERF="$SPA_DIR/linux/tools/perf/perf"
MODIFY_UNCORE_FREQ="$SPA_DIR/modify-uncore-freq.sh"
PROCESS_SCRIPT="$SCRIPT_DIR/process_slice.py"

export GAPBS_DIR="/mnt/sda4/gapbs"
export GAPBS_GRAPH_DIR="/mnt/sda4/gapbs/benchmark/graphs"

# Output for aggregated data
AGG_OUTPUT="$SCRIPT_DIR/all_training_slices.csv"
rm -f "$AGG_OUTPUT"
# We will append header from first file later

# Read workloads from file
if [ "$#" -eq 1 ]; then
    WORKLOADS_FILE="$1"
    # Handle relative path if passed
    if [[ ! "$WORKLOADS_FILE" = /* ]]; then
        WORKLOADS_FILE="$PWD/$WORKLOADS_FILE"
    fi
else
    WORKLOADS_FILE="$SCRIPT_DIR/w.txt"
fi

if [ ! -f "$WORKLOADS_FILE" ]; then
    echo "Workloads file '$WORKLOADS_FILE' not found!"
    exit 1
fi

# Function to run single workload
run_workload() {
    local workload_dir=$1
    local memory_node=$2 # from w.txt (ignored for now, we force Node 0 and Node 1)
    
    echo "========================================"
    echo "Processing Workload: $workload_dir"
    echo "========================================"
    
    cd "$SCRIPT_DIR/$workload_dir" || return

    if [ ! -f "cmd.sh" ]; then
        echo "cmd.sh not found in $workload_dir, skipping..."
        cd "$SCRIPT_DIR"
        return
    fi

    # Extract command
    # cmd.sh usually contains the full command line.
    # We'll just execute it via bash, but we need to prepend perf.
    # Trick: Read the content of cmd.sh into a variable
    CMD=$(cat cmd.sh)
    
    # Extract Graph File for vmtouch (heuristic: look for -f flag)
    # This is a bit brittle, but fits existing patterns
    GRAPH_FILE=$(echo $CMD | grep -o "\-f [^ ]*" | awk '{print $2}')
    
    mkdir -p results_ts

    # Define Events
    EVENTS="instructions,cycles,CYCLE_ACTIVITY.STALLS_L3_MISS,OFFCORE_REQUESTS_OUTSTANDING.CYCLES_WITH_DEMAND_DATA_RD,OFFCORE_REQUESTS.DEMAND_DATA_RD,OFFCORE_REQUESTS_OUTSTANDING.DEMAND_DATA_RD,EXE_ACTIVITY.2_PORTS_UTIL"

    # --- Helper: Load Graph ---
    load_graph() {
        local node=$1
        if [ ! -z "$GRAPH_FILE" ] && [ -f "$GRAPH_FILE" ]; then
            echo "  -> Loading graph $GRAPH_FILE to Node $node..."
            numactl --membind $node -- /usr/bin/vmtouch -f -t "$GRAPH_FILE" -m 64G
        fi
        sleep 5
    }

    # --- 1. Local Run ---
    echo "  -> Running Local (Node 0)..."
    sudo sync && echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null
    load_graph 0
    
    sudo numactl --cpunodebind 0 --membind 0 \
        $PERF stat -I 100 -x, -e $EVENTS -o results_ts/local.csv \
        -- bash -c "$CMD" < /dev/null

    # --- 2. Remote Run ---
    # Set frequency for Remote simulation
    sudo $MODIFY_UNCORE_FREQ 1200000 2000000 1200000 2000000
    
    echo "  -> Running Remote (Node 1)..."
    sudo sync && echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null
    load_graph 1
    
    sudo numactl --cpunodebind 0 --membind 1 \
        $PERF stat -I 100 -x, -e $EVENTS -o results_ts/remote.csv \
        -- bash -c "$CMD" < /dev/null
        
    # Restore frequency
    sudo $MODIFY_UNCORE_FREQ 1200000 2000000 1200000 2000000

    # --- 3. Process Data ---
    echo "  -> Processing Data..."
    python3 "$PROCESS_SCRIPT" results_ts/local.csv results_ts/remote.csv results_ts/slice_data.csv
    
    # --- 4. Aggregate ---
    if [ -f "results_ts/slice_data.csv" ]; then
        # Add Workload Name column
        # Use sed to prepend column to each line (except header? logic is tricky)
        # Simpler: Load in python or just cat.
        # Let's just append to global file.
        
        # If AGG_OUTPUT is empty, copy header
        if [ ! -f "$AGG_OUTPUT" ]; then
            head -n 1 results_ts/slice_data.csv | sed "s/^/workload,/" > "$AGG_OUTPUT"
        fi
        
        # Append data (skip header), prepend workload name
        tail -n +2 results_ts/slice_data.csv | sed "s/^/$workload_dir,/" >> "$AGG_OUTPUT"
        echo "  -> Added to aggregate dataset."
    fi

    cd "$SCRIPT_DIR"
}

# Read workloads into array to avoid stdin conflict
mapfile -t WORKLOADS < "$WORKLOADS_FILE"

# Main Loop
for line in "${WORKLOADS[@]}"; do
    # Skip empty lines or comments
    [[ "$line" =~ ^#.*$ ]] && continue
    [[ -z "$line" ]] && continue
    
    workload=$(echo $line | awk '{print $1}')
    mem=$(echo $line | awk '{print $2}')
    
    run_workload "$workload" "$mem"
done

echo "Done. All training data saved to $AGG_OUTPUT"

# Organize data into collection_data structure
if [ -f "$SCRIPT_DIR/organize_data.sh" ]; then
    echo "Running data organization..."
    "$SCRIPT_DIR/organize_data.sh"
fi
