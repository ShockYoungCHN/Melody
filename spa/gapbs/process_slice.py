import pandas as pd
import numpy as np
import sys
import os
from scipy.interpolate import interp1d

# Usage: python3 process_slice.py <local_csv> <remote_csv> <output_csv>
if len(sys.argv) != 4:
    print("Usage: python3 process_slice.py <local_csv> <remote_csv> <output_csv>")
    sys.exit(1)

LOCAL_CSV = sys.argv[1]
REMOTE_CSV = sys.argv[2]
OUTPUT_CSV = sys.argv[3]

# Config
N_BINS = 1000  # Fixed resolution for now

def load_perf_csv(filepath):
    data = []
    try:
        with open(filepath, 'r') as f:
            for line in f:
                if line.startswith('#') or not line.strip():
                    continue
                parts = line.split(',')
                if len(parts) < 4:
                    continue
                try:
                    ts = float(parts[0])
                    val = float(parts[1])
                    event = parts[3].strip()
                    data.append({'timestamp': ts, 'value': val, 'event': event})
                except ValueError:
                    continue
    except FileNotFoundError:
        print(f"Error: File {filepath} not found.")
        sys.exit(1)
    
    if not data:
        print(f"Error: No valid data found in {filepath}")
        sys.exit(1)

    df = pd.DataFrame(data)
    # pivot_table aggregation: sum or first? 
    # For system-wide -I, usually 'first' if uncore, but here we bind to specific CPUs.
    # Assuming one event per timestamp per type.
    df_pivot = df.pivot_table(index='timestamp', columns='event', values='value', aggfunc='first')
    df_pivot = df_pivot.sort_index()
    return df_pivot

print(f"Processing {LOCAL_CSV} and {REMOTE_CSV}...")
local_df = load_perf_csv(LOCAL_CSV)
remote_df = load_perf_csv(REMOTE_CSV)

# --- Data Rescaling (Handling perf missed counts) ---
total_local_instr = local_df.get('instructions', pd.Series([0])).sum()
total_remote_instr = remote_df.get('instructions', pd.Series([0])).sum()

if total_local_instr > 0 and total_remote_instr > 0:
    ratio = total_remote_instr / total_local_instr
    if ratio > 2.0:
        print(f"WARNING: Huge instruction discrepancy (Ratio: {ratio:.2f}). Scaling Local data...")
        for col in local_df.columns:
             local_df[col] = local_df[col] * ratio

# Filter incomplete
local_df = local_df.dropna()
remote_df = remote_df.dropna()

def process_cumulative(df):
    df = df.fillna(0)
    cum_df = df.cumsum()
    cum_df['timestamp'] = df.index # This is cumulative time from perf
    if 'instructions' in cum_df.columns:
        cum_df['cumulative_instructions'] = cum_df['instructions']
    else:
        print("Error: 'instructions' event missing in CSV")
        sys.exit(1)
    return cum_df

local_cum = process_cumulative(local_df)
remote_cum = process_cumulative(remote_df)

# --- Resampling ---
min_instr = 0
max_instr = min(local_cum['cumulative_instructions'].iloc[-1], remote_cum['cumulative_instructions'].iloc[-1])

# Adaptive Binning: Ensure we don't over-sample if the run was very short
# But we want at least N_BINS if possible.
checkpoints = np.linspace(min_instr, max_instr, N_BINS + 1)

def resample_dataset(cum_df, target_instr_points):
    src_x = np.concatenate(([0], cum_df['cumulative_instructions'].values))
    interp_funcs = {}
    for col in cum_df.columns:
        src_y = np.concatenate(([0], cum_df[col].values))
        interp_funcs[col] = interp1d(src_x, src_y, kind='linear', fill_value='extrapolate')
        
    new_data = {}
    for col, func in interp_funcs.items():
        new_data[col] = func(target_instr_points)
        
    resampled_df = pd.DataFrame(new_data)
    interval_df = resampled_df.diff().iloc[1:].copy()
    interval_df = interval_df.reset_index(drop=True)
    interval_df['interval_seconds'] = interval_df['timestamp'] # timestamp col was cumulative time
    return interval_df

local_binned = resample_dataset(local_cum, checkpoints)
remote_binned = resample_dataset(remote_cum, checkpoints)

# --- Calculate Metrics & Label ---
mask = local_binned['interval_seconds'] > 1e-9
local_binned = local_binned[mask]
remote_binned = remote_binned[mask]

# The Label
remote_binned['Actual_Slowdown'] = (remote_binned['interval_seconds'] - local_binned['interval_seconds']) / local_binned['interval_seconds']

# Features (Calculated from Remote run usually, or Local? 
# Ideally we predict Slowdown based on "What if we run this on Remote?" 
# But typically prediction models use Local (Profiling) features to predict Remote behavior.
# HOWEVER, in our plot script, we calculated features from REMOTE data (df_analysis = remote_binned).
# Let's stick to that for consistency: We are characterizing the workload's behavior *on the target system* (if we could run it there) 
# OR we assume features are intrinsic.
# actually, for prediction, we usually have Local run features. 
# But let's save BOTH Local and Remote features side-by-side so we can choose later during training.

# Let's construct a combined dataset
# Prefix columns
df_out = pd.DataFrame()

# Label
df_out['Actual_Slowdown'] = remote_binned['Actual_Slowdown']

# Local Features
for col in local_binned.columns:
    if col not in ['interval_seconds', 'timestamp', 'cumulative_instructions']:
         # Rate per cycle or per instruction is better
        if 'cycles' in local_binned.columns and local_binned['cycles'].iloc[0] > 0:
             df_out[f'L_{col}_per_cycle'] = local_binned[col] / local_binned['cycles']
        if 'instructions' in local_binned.columns and local_binned['instructions'].iloc[0] > 0:
             df_out[f'L_{col}_per_instr'] = local_binned[col] / local_binned['instructions']
        df_out[f'L_{col}_raw'] = local_binned[col]

# Remote Features
for col in remote_binned.columns:
    if col not in ['interval_seconds', 'timestamp', 'cumulative_instructions', 'Actual_Slowdown', 'Local_Interval_Time']:
        if 'cycles' in remote_binned.columns:
             df_out[f'R_{col}_per_cycle'] = remote_binned[col] / remote_binned['cycles']
        if 'instructions' in remote_binned.columns:
             df_out[f'R_{col}_per_instr'] = remote_binned[col] / remote_binned['instructions']
        df_out[f'R_{col}_raw'] = remote_binned[col]

# Add metadata
df_out['bin_id'] = range(len(df_out))

# Save
print(f"Saving {len(df_out)} samples to {OUTPUT_CSV}...")
df_out.to_csv(OUTPUT_CSV, index=False)
