#!/usr/bin/env python3
import pandas as pd
import matplotlib.pyplot as plt
import sys
import argparse
from pathlib import Path
import numpy as np

# Default Config
GBDT_PRED_FILE = 'spa/proc/out/multi/predictions.csv'
LSTM_PRED_FILE = 'spa/proc/out/lstm/predictions_lstm.csv'
SOURCE_DATA_FILE = 'spa/gapbs/all_training_slices.csv'
SEQ_LEN = 20

# Hyperbolic Model Constants (Pre-fitted)
A_FIT = 0.317760
B_FIT = 7.329282

def parse_args():
    p = argparse.ArgumentParser(description="Plot slowdown comparison for a specific workload")
    p.add_argument("--workload", type=str, required=True, help="Name of the workload to plot (e.g., bc-twitter)")
    p.add_argument("--output", type=str, default=None, help="Output path for the plot. Defaults to spa/proc/comparison_<workload>.png")
    p.add_argument("--smooth", type=int, default=10, help="Window size for smoothing. Default 10.")
    return p.parse_args()

def main():
    args = parse_args()
    WORKLOAD = args.workload
    SMOOTH_WINDOW = args.smooth
    
    if args.output:
        OUTPUT_PLOT = args.output
    else:
        OUTPUT_PLOT = f'spa/proc/comparison_{WORKLOAD}.png'

    print(f"Plotting comparison for {WORKLOAD} with smoothing {SMOOTH_WINDOW}...")
    
    # 1. Load Predictions
    try:
        df_gbdt = pd.read_csv(GBDT_PRED_FILE)
        df_lstm = pd.read_csv(LSTM_PRED_FILE)
    except FileNotFoundError as e:
        print(f"Error: {e}")
        return

    # 2. Load Source Data for Feature Calculation
    try:
        df_source = pd.read_csv(SOURCE_DATA_FILE)
        df_source = df_source.replace([np.inf, -np.inf], np.nan).dropna(subset=['Actual_Slowdown'])
        
        if len(df_source) != len(df_gbdt):
            print("Warning: Source/Prediction length mismatch.")
        else:
            # --- Calculate Components ---
            # P = Stalls / Cycles
            stalls = df_source['L_CYCLE_ACTIVITY.STALLS_L3_MISS_raw']
            cycles = df_source['L_cycles_raw']
            P = stalls / cycles.replace(0, np.nan)
            
            # AOL = A1 / A3
            # A1: Cycles with >= 1 outstanding
            A1 = df_source['L_OFFCORE_REQUESTS_OUTSTANDING.CYCLES_WITH_DEMAND_DATA_RD_raw']
            # A3: Total requests
            A3 = df_source['L_OFFCORE_REQUESTS.DEMAND_DATA_RD_raw']
            
            AOL = A1 / A3.replace(0, np.nan)
            
            # Hyperbolic Model: S = P * K_hat
            # K_hat = 1 / (a + b/AOL)
            # Apply np.clip to AOL as per predict_S definition to handle division by zero
            AOL_clipped = np.clip(AOL, 1e-12, None)
            K_hat = 1.0 / (A_FIT + B_FIT / AOL_clipped)
            
            df_gbdt['Hyperbolic_Pred'] = (P * K_hat).values
            df_gbdt['P'] = P.values # Keep base P for reference if needed (not plotting)
            
            print("Calculated Hyperbolic Predictor.")
                
    except FileNotFoundError:
        print("Error: Source data not found.")
        return

    # 3. Align LSTM
    workload_counts = df_gbdt['workload_name'].value_counts(sort=False)
    lstm_aligned = []
    curr_idx = 0
    unique_ws = df_gbdt['workload_name'].unique()
    
    for w in unique_ws:
        n = len(df_gbdt[df_gbdt['workload_name'] == w])
        n_lstm = n - SEQ_LEN + 1
        if n_lstm <= 0:
            lstm_aligned.extend([np.nan]*n)
            continue
        
        chunk = df_lstm.iloc[curr_idx : curr_idx + n_lstm]['Predicted'].values
        curr_idx += n_lstm
        lstm_aligned.extend([np.nan]*(SEQ_LEN-1) + list(chunk))
        
    df_gbdt['lstm_pred'] = lstm_aligned
    
    # 4. Filter & Smooth
    target_df = df_gbdt[df_gbdt['workload_name'] == WORKLOAD].reset_index(drop=True)
    if len(target_df) == 0:
        print(f"Error: Workload {WORKLOAD} not found.")
        return

    if SMOOTH_WINDOW > 1:
        cols = ['actual_slowdown', 'lstm_pred', 'Hyperbolic_Pred']
        for c in cols:
            if c in target_df.columns:
                target_df[c] = target_df[c].rolling(window=SMOOTH_WINDOW, min_periods=1).mean()

    # 5. Plot
    plt.figure(figsize=(12, 6))
    # X-axis: Progress %
    x = np.linspace(0, 100, len(target_df))
    
    # Black: Actual
    plt.plot(x, target_df['actual_slowdown'], label='Actual Slowdown', color='black', linewidth=2, alpha=0.8)
    
    # Blue: LSTM
    plt.plot(x, target_df['lstm_pred'], label='LSTM Prediction', color='blue', linestyle='-', alpha=0.9, linewidth=2)
    
    # Green: Hyperbolic AOL
    if 'Hyperbolic_Pred' in target_df.columns:
        plt.plot(x, target_df['Hyperbolic_Pred'], label='Hyperbolic Model (AOL)', color='green', linestyle='-.', alpha=0.8, linewidth=2)
    
    # Limits
    max_val = max(target_df['actual_slowdown'].max(), target_df['lstm_pred'].max(), target_df.get('Hyperbolic_Pred', pd.Series([0])).max())
    y_limit = max(max_val * 1.1, 0.1)
    
    plt.title(f'Slowdown Prediction: {WORKLOAD} (Smoothed)')
    plt.xlabel('Execution Progress (%)')
    plt.ylabel('Slowdown')
    plt.legend()
    plt.grid(True, alpha=0.3)
    plt.ylim(bottom=0, top=y_limit)
    plt.xlim(0, 100)
    
    plt.tight_layout()
    plt.savefig(OUTPUT_PLOT)
    print(f"Plot saved to {OUTPUT_PLOT}")

if __name__ == "__main__":
    main()
