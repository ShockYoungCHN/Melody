#!/usr/bin/env python3
"""
Train a Sequence Model (LSTM) for Slowdown Prediction using Slice Data.

Methodology:
1. Load all_training_slices.csv.
2. Group data by workload to preserve temporal order.
3. Create sliding window sequences (X: [t-seq_len, ..., t-1], y: [t]).
   Actually, we typically predict y[t] using X[t-seq_len+1 ... t].
   Let's use X[t-seq_len ... t-1] to predict y[t] ? 
   Or X[t-seq_len+1 ... t] to predict y[t]? 
   Standard: Predict target at current step t using features from t (and history).
   So input is sequence of features X_{t-L+1}...X_t, output is y_t.
4. Perform Leave-One-Workload-Out Cross-Validation.
5. Normalize data properly (Fit on Train, Transform Test).
"""

import argparse
import json
from pathlib import Path
import numpy as np
import pandas as pd
import torch
import torch.nn as nn
import torch.optim as optim
from torch.utils.data import Dataset, DataLoader
from sklearn.preprocessing import StandardScaler
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
import joblib

# --- Device Config ---
DEVICE = torch.device("cuda" if torch.cuda.is_available() else "cpu")
print(f"Using device: {DEVICE}")

# --- 1. Dataset Class ---
class SliceSequenceDataset(Dataset):
    def __init__(self, X_data, y_data, seq_len):
        """
        X_data: (Total_Slices, Num_Features) - Normalized numpy array
        y_data: (Total_Slices, ) - Numpy array
        seq_len: Length of sequence window
        workload_indices: List of (start, end) indices for each workload block to avoid cross-workload sequencing.
        """
        self.X = torch.tensor(X_data, dtype=torch.float32)
        self.y = torch.tensor(y_data, dtype=torch.float32).unsqueeze(1) # (N, 1)
        self.seq_len = seq_len

    def __len__(self):
        return len(self.X) - self.seq_len + 1

    def __getitem__(self, idx):
        # idx range: [0, len(self.X) - seq_len]
        # x_seq: X[idx : idx + seq_len]
        # y_target: y[idx + seq_len - 1] (The target corresponding to the last step of the sequence)
        
        x_seq = self.X[idx : idx + self.seq_len]
        y_target = self.y[idx + self.seq_len - 1]
        return x_seq, y_target

# --- 2. Model Definition ---
class SlowdownLSTM(nn.Module):
    def __init__(self, input_dim, hidden_dim, num_layers, output_dim=1, dropout=0.2):
        super(SlowdownLSTM, self).__init__()
        self.hidden_dim = hidden_dim
        self.num_layers = num_layers
        
        self.lstm = nn.LSTM(input_dim, hidden_dim, num_layers, batch_first=True, dropout=dropout)
        self.fc = nn.Linear(hidden_dim, output_dim)
        
    def forward(self, x):
        # x shape: (batch_size, seq_len, input_dim)
        # Initialize hidden states (optional, defaults to 0)
        h0 = torch.zeros(self.num_layers, x.size(0), self.hidden_dim).to(x.device)
        c0 = torch.zeros(self.num_layers, x.size(0), self.hidden_dim).to(x.device)
        
        # Forward propagate LSTM
        out, _ = self.lstm(x, (h0, c0)) 
        
        # out shape: (batch_size, seq_len, hidden_dim)
        # Decode the hidden state of the last time step
        out = self.fc(out[:, -1, :])
        return out

# --- 3. Helper Functions ---

def create_sequences_from_workload_list(df_list, seq_len, feature_cols):
    """
    Takes a list of DataFrames (one per workload).
    Concatenates them into X and y tensors, BUT carefully managing boundaries.
    Actually, simpler strategy:
    For each workload dataframe:
       Create sequences.
    Then concatenate all sequences.
    """
    all_X_seqs = []
    all_y_targets = []
    
    for df in df_list:
        # Select only specified features
        X = df[feature_cols].values
        y = df['Actual_Slowdown'].values
        
        num_samples = len(X)
        if num_samples < seq_len:
            continue # Skip workloads shorter than sequence length
            
        # Create sequences for this workload
        # Vectorized sliding window is faster, but loop is readable
        for i in range(num_samples - seq_len + 1):
            all_X_seqs.append(X[i : i + seq_len])
            all_y_targets.append(y[i + seq_len - 1])
            
    return np.array(all_X_seqs), np.array(all_y_targets)

def train_model(model, train_loader, criterion, optimizer, epochs):
    model.train()
    for epoch in range(epochs):
        for x_batch, y_batch in train_loader:
            x_batch, y_batch = x_batch.to(DEVICE), y_batch.to(DEVICE)
            
            optimizer.zero_grad()
            outputs = model(x_batch)
            loss = criterion(outputs, y_batch)
            loss.backward()
            optimizer.step()

def evaluate_model(model, test_loader):
    model.eval()
    predictions = []
    actuals = []
    with torch.no_grad():
        for x_batch, y_batch in test_loader:
            x_batch = x_batch.to(DEVICE)
            outputs = model(x_batch)
            predictions.extend(outputs.cpu().numpy().flatten())
            actuals.extend(y_batch.numpy().flatten())
    return np.array(predictions), np.array(actuals)

def calculate_mlp(df):
    try:
        num = df['L_OFFCORE_REQUESTS_OUTSTANDING.DEMAND_DATA_RD_per_cycle']
        den = df['L_OFFCORE_REQUESTS_OUTSTANDING.CYCLES_WITH_DEMAND_DATA_RD_per_cycle']
        mlp = num / den.replace(0, np.nan)
        return mlp.fillna(0)
    except KeyError:
        return pd.Series(0, index=df.index)

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--seq-len', type=int, default=20)
    parser.add_argument('--hidden-dim', type=int, default=64)
    parser.add_argument('--layers', type=int, default=2)
    parser.add_argument('--epochs', type=int, default=15)
    parser.add_argument('--batch-size', type=int, default=64)
    parser.add_argument('--lr', type=float, default=0.001)
    parser.add_argument('--out-dir', type=str, default='spa/proc/out/lstm')
    args = parser.parse_args()
    
    out_path = Path(args.out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    # 1. Load Data
    data_path = "spa/gapbs/all_training_slices.csv"
    print(f"Loading data from {data_path}...")
    df_raw = pd.read_csv(data_path)
    
    # Clean Inf/NaN
    df_raw = df_raw.replace([np.inf, -np.inf], np.nan).dropna(subset=['Actual_Slowdown'])
    
    # Add MLP Feature
    df_raw['L_MLP'] = calculate_mlp(df_raw)
    
    # Select Features (Same logic as GBDT script: Local + Rate + MLP)
    feature_cols = []
    for col in df_raw.columns:
        if col.startswith("L_") and ("_per_instr" in col or "_per_cycle" in col or col == "L_MLP"):
            if "_raw" not in col:
                feature_cols.append(col)
    
    print(f"Selected {len(feature_cols)} features.")
    
    # Group by Workload
    unique_workloads = df_raw['workload'].unique()
    workload_dfs = {w: df_raw[df_raw['workload'] == w].reset_index(drop=True) for w in unique_workloads}
    
    # LOO Loop
    all_preds = []
    all_actuals = []
    
    print(f"Starting LOO CV on {len(unique_workloads)} workloads...")
    
    loo_metrics = []

    for test_workload in unique_workloads:
        # Split Data
        train_dfs = [df for w, df in workload_dfs.items() if w != test_workload]
        test_df = workload_dfs[test_workload]
        
        # Normalize Features
        # Need to concatenate training data to fit scaler
        train_concat = pd.concat(train_dfs, ignore_index=True)
        
        scaler = StandardScaler()
        X_train_raw = train_concat[feature_cols].values
        scaler.fit(X_train_raw)
        
        # Transform individual DFs (to keep sequence boundaries)
        # Helper to transform and keep DF structure
        def transform_df(df, scaler, cols):
            d = df.copy()
            d[cols] = scaler.transform(d[cols].values)
            return d
            
        train_dfs_norm = [transform_df(df, scaler, feature_cols) for df in train_dfs]
        test_df_norm = transform_df(test_df, scaler, feature_cols)
        
        # Create Sequences
        X_train, y_train = create_sequences_from_workload_list(train_dfs_norm, args.seq_len, feature_cols)
        X_test, y_test = create_sequences_from_workload_list([test_df_norm], args.seq_len, feature_cols)
        
        if len(X_test) == 0:
            print(f"Warning: Test workload {test_workload} too short for sequence length {args.seq_len}")
            continue
            
        # Datasets & Loaders
        train_dataset = SliceSequenceDataset(X_train, y_train, args.seq_len) # Actually create_sequences returns arrays directly usable? No, dataset wrapper useful for batching.
        # Wait, SliceSequenceDataset in my definition expected 2D array and did sliding window internally.
        # But `create_sequences_from_workload_list` ALREADY creates 3D arrays (N, Seq, Feat).
        # I need a simpler Dataset class for pre-sliced 3D data.
        
        class PreSlicedDataset(Dataset):
            def __init__(self, X, y):
                self.X = torch.tensor(X, dtype=torch.float32)
                self.y = torch.tensor(y, dtype=torch.float32).unsqueeze(1)
            def __len__(self): return len(self.X)
            def __getitem__(self, i): return self.X[i], self.y[i]
            
        train_loader = DataLoader(PreSlicedDataset(X_train, y_train), batch_size=args.batch_size, shuffle=True)
        test_loader = DataLoader(PreSlicedDataset(X_test, y_test), batch_size=args.batch_size, shuffle=False)
        
        # Model
        model = SlowdownLSTM(input_dim=len(feature_cols), 
                             hidden_dim=args.hidden_dim, 
                             num_layers=args.layers).to(DEVICE)
        
        criterion = nn.MSELoss()
        optimizer = optim.Adam(model.parameters(), lr=args.lr)
        
        # Train
        train_model(model, train_loader, criterion, optimizer, args.epochs)
        
        # Eval
        preds, actuals = evaluate_model(model, test_loader)
        
        # Metrics for this fold
        r2 = r2_score(actuals, preds)
        mae = mean_absolute_error(actuals, preds)
        print(f"  Test: {test_workload:15s} | R2: {r2:.4f} | MAE: {mae:.4f}")
        
        all_preds.extend(preds)
        all_actuals.extend(actuals)
        loo_metrics.append({'workload': test_workload, 'r2': r2, 'mae': mae})

# ==========================================
# 5. Final Results
# ==========================================
final_r2 = r2_score(overall_actuals, overall_preds)
final_mae = mean_absolute_error(overall_actuals, overall_preds)

print("-" * 60)
print(f"{'OVERALL':<15} | {final_r2:10.4f} | {final_mae:10.4f}")
print("-" * 60)

# Optional: Plot Scatter
# plt.figure(figsize=(6,6))
# plt.scatter(overall_actuals, overall_preds, alpha=0.1, s=1)
# plt.plot([min(overall_actuals), max(overall_actuals)], [min(overall_actuals), max(overall_actuals)], 'r--')
# plt.xlabel("Actual Slowdown")
# plt.ylabel("Predicted Slowdown")
# plt.title(f"LSTM Overall Prediction (R2={final_r2:.3f})")
# plt.show()

# --- Train and Save Final Model on ALL Data ---
print("\nTraining final model on ALL data for deployment...")
# Prepare all data for final training
X_all, y_all = create_sequences(train_dfs_scaled, SEQ_LEN, feature_cols) # This needs rethinking. train_dfs_scaled is just the last fold's train data.
# Better: recreate from df_all_scaled.
df_all_scaled = scale_df(df_all) # Scale all data
X_all_final, y_all_final = create_sequences([df_all_scaled], SEQ_LEN, feature_cols)

if len(X_all_final) == 0:
    print("Warning: Not enough data to train final model after sequence generation.")
else:
    final_model = SlowdownLSTM(len(feature_cols), HIDDEN_DIM, NUM_LAYERS).to(DEVICE)
    final_optimizer = optim.Adam(final_model.parameters(), lr=LR)
    final_criterion = nn.MSELoss()
    final_loader = DataLoader(SequenceDataset(X_all_final, y_all_final), batch_size=BATCH_SIZE, shuffle=True)
    
    print(f"Training final model for {EPOCHS} epochs on {len(X_all_final)} samples...")
    for epoch in range(EPOCHS):
        train_epoch(final_model, final_loader, final_criterion, final_optimizer)
    
    model_save_path = out_path / 'final_lstm_model.pth'
    torch.save(final_model.state_dict(), model_save_path)
    print(f"Final LSTM model saved to {model_save_path}")
    
    # Also save the scaler used for the final model
    scaler_save_path = out_path / 'final_lstm_scaler.joblib'
    joblib.dump(scaler, scaler_save_path) # NOTE: This 'scaler' is the one from the last LOO fold.
    # It's better to fit a new scaler on ALL data.
    
    # Fit scaler on ALL data
    final_scaler = StandardScaler()
    final_scaler.fit(df_all[feature_cols].values)
    joblib.dump(final_scaler, scaler_save_path)
    print(f"Final StandardScaler saved to {scaler_save_path}")

if __name__ == '__main__':
    main()
