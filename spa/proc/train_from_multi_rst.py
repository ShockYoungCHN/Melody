#!/usr/bin/env python3
"""
Train slowdown model from slice data (all_training_slices.csv).

Flow:
  - Load all_training_slices.csv
  - Feature Engineering:
    - SELECT only Local metrics (L_*) to simulate real prediction scenario.
    - SELECT only Rate metrics (*_per_instr, *_per_cycle) to ensure generalization across different slice sizes.
    - DROP Raw counts (*_raw) and Remote metrics (R_*).
  - Train GradientBoostingRegressor using Leave-One-Workload-Out cross-validation
  - Save metrics, predictions, and the trained model.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Dict, List

import joblib
import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.model_selection import LeaveOneOut


def evaluate_model_with_splitter(model_instance, X_data: pd.DataFrame, y_data: pd.Series, splitter):
    preds_local = np.zeros(len(X_data))
    for tr_idx, te_idx in splitter:
        m = clone(model_instance)
        m.fit(X_data.iloc[tr_idx], y_data.iloc[tr_idx])
        preds_local[te_idx] = m.predict(X_data.iloc[te_idx])
    
    mae = mean_absolute_error(y_data, preds_local)
    rmse = float(np.sqrt(mean_squared_error(y_data, preds_local)))
    # Avoid division by zero for MAPE
    mape = float(np.mean(np.abs((y_data - preds_local) / np.clip(np.abs(y_data), 1e-9, None))))
    r2 = r2_score(y_data, preds_local)
    return {"mae": mae, "rmse": rmse, "mape": mape, "r2": r2}, preds_local


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Train slowdown model from pre-processed slice data")
    p.add_argument("--out-dir", type=Path, default=Path("spa/proc/out/multi"))
    return p.parse_args()


def main() -> None:
    args = parse_args()
    out_root = args.out_dir.resolve()
    out_root.mkdir(parents=True, exist_ok=True)

    # 1. Load Data
    print("Loading pre-processed slice data from spa/gapbs/all_training_slices.csv...")
    data_path = Path("spa/gapbs/all_training_slices.csv")
    if not data_path.exists():
        raise SystemExit(f"Error: {data_path} not found. Please run spa/gapbs/run_all_slices.sh first.")

    df_all = pd.read_csv(data_path)
    
    # Clean data: Drop rows where Actual_Slowdown is inf or nan
    original_len = len(df_all)
    df_all = df_all.replace([np.inf, -np.inf], np.nan).dropna(subset=['Actual_Slowdown'])
    if len(df_all) < original_len:
        print(f"Dropped {original_len - len(df_all)} rows with invalid Label values.")

    # --- Feature Engineering: Add MLP ---
    # MLP = Average number of outstanding requests when at least one is outstanding.
    # Derived from: Total_Outstanding_Sum / Total_Cycles_With_Outstanding
    # Equivalent to: Rate_Outstanding_Sum / Rate_Cycles_With_Outstanding
    
    try:
        num = df_all['L_OFFCORE_REQUESTS_OUTSTANDING.DEMAND_DATA_RD_per_cycle']
        den = df_all['L_OFFCORE_REQUESTS_OUTSTANDING.CYCLES_WITH_DEMAND_DATA_RD_per_cycle']
        
        # Avoid division by zero
        df_all['L_MLP'] = num / den.replace(0, np.nan)
        df_all['L_MLP'] = df_all['L_MLP'].fillna(0) # If no memory activity, MLP is 0 (or 1?) Let's say 0.
        
        print("Successfully calculated and added 'L_MLP' feature.")
    except KeyError as e:
        print(f"Warning: Could not calculate MLP, missing columns: {e}")

    # 2. Intelligent Feature Selection
    # Goal: Predict Remote Slowdown using ONLY Local Profiling Rates.
    
    all_cols = df_all.columns.tolist()
    selected_features = []
    
    for col in all_cols:
        # Filter 1: Must be a Local metric (L_)
        if not col.startswith("L_"):
            continue
            
        # Filter 2: Must be a Rate metric (_per_instr or _per_cycle)
        # We exclude _raw because it correlates with slice duration, not code property.
        if "_raw" in col:
            continue
            
        # Filter 3: Exclude ID columns (just in case)
        if col in ['workload', 'bin_id', 'Actual_Slowdown']:
            continue
            
        selected_features.append(col)

    X = df_all[selected_features]
    y = df_all['Actual_Slowdown']
    workload_names = df_all['workload']
    
    print(f"Loaded {len(df_all)} valid slices.")
    print(f"Using {len(selected_features)} SCIENTIFIC features (Local Only, Rates Only):")
    for f in selected_features:
        print(f"  - {f}")

    # 3. Define Model (Increased complexity slightly due to more data)
    model = GradientBoostingRegressor(
        loss="squared_error",
        learning_rate=0.1,     # Increased from 0.05
        n_estimators=200,      # Increased from 50 -> 200
        max_depth=4,           # Increased from 2 -> 4
        min_samples_leaf=20,   # Keep robust
        random_state=42,
        subsample=0.8,
    )

    # 4. Leave-One-Workload-Out CV
    print("\nStarting Leave-One-Workload-Out cross-validation...")
    unique_workloads = workload_names.unique()
    
    loo_workload_splitter = []
    for unique_w in unique_workloads:
        # Proper indexing using .values for numpy array indexing in splitter
        test_mask = (workload_names == unique_w)
        train_indices = np.where(~test_mask)[0]
        test_indices = np.where(test_mask)[0]
        loo_workload_splitter.append((train_indices, test_indices))

    metrics, preds = evaluate_model_with_splitter(model, X, y, loo_workload_splitter)
    
    # Train final model on ALL data
    final_model = clone(model).fit(X, y)

    # Print Metrics
    print("\n================ RESULTS ================")
    print(f"R2 Score: {metrics['r2']:.4f}")
    print(f"MAE:      {metrics['mae']:.4f}")
    print(f"RMSE:     {metrics['rmse']:.4f}")
    print("=========================================")

    # Feature Importance
    importances = None
    if hasattr(final_model, "feature_importances_"):
        importances = {feat: float(w) for feat, w in zip(X.columns, final_model.feature_importances_)}
        print("\nTop 10 Feature Importances:")
        for feat, w in sorted(importances.items(), key=lambda kv: kv[1], reverse=True)[:10]:
            print(f"  {feat}: {w:.6f}")

    # Save artifacts
    pd.DataFrame(
        {
            "workload_name": workload_names.values,
            "actual_slowdown": y.values,
            "predicted_slowdown": preds,
            "abs_error": np.abs(y.values - preds),
        }
    ).to_csv(out_root / "predictions.csv", index=False)

    with (out_root / "metrics.json").open("w") as fh:
        json.dump(
            {
                "data_source": str(data_path.resolve()),
                "metrics": metrics,
                "model_params": final_model.get_params(),
                "features": list(X.columns),
                "feature_importances": importances,
            },
            fh,
            indent=2,
        )
    
    bundle = {"model": final_model, "feature_columns": list(X.columns)}
    joblib.dump(bundle, out_root / "model.joblib")
    print(f"\nModel saved to {out_root / 'model.joblib'}")


if __name__ == "__main__":
    main()
