#!/bin/bash

# Define base directory and target collection directory
BASE_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd) # This is spa/gapbs
COLLECTION_DIR="$BASE_DIR/collection_data"

# Clean previous collection
if [ -d "$COLLECTION_DIR" ]; then
    echo "Cleaning existing collection_data directory: $COLLECTION_DIR"
    rm -rf "$COLLECTION_DIR"
fi

echo "Organizing data into: $COLLECTION_DIR"
mkdir -p "$COLLECTION_DIR"

# Loop through all workload directories (e.g., bc-kron, tc-twitter)
for WORKLOAD_DIR in "$BASE_DIR"/*-*; do
    if [ -d "$WORKLOAD_DIR" ]; then
        WORKLOAD_NAME=$(basename "$WORKLOAD_DIR")
        SOURCE_RESULTS_DIR="$WORKLOAD_DIR/results_ts"
        TARGET_WORKLOAD_COLLECTION_DIR="$COLLECTION_DIR/$WORKLOAD_NAME"
        TARGET_RESULTS_DIR="$TARGET_WORKLOAD_COLLECTION_DIR/results_ts"

        if [ -d "$SOURCE_RESULTS_DIR" ]; then
            echo "Processing $WORKLOAD_NAME..."
            mkdir -p "$TARGET_WORKLOAD_COLLECTION_DIR"
            # Move the results_ts directory
            mv "$SOURCE_RESULTS_DIR" "$TARGET_WORKLOAD_COLLECTION_DIR/"
            echo "  Moved $SOURCE_RESULTS_DIR to $TARGET_RESULTS_DIR"
        else
            echo "  No results_ts directory found for $WORKLOAD_NAME, skipping."
        fi
    fi
done

echo "Data organization complete."
