import csv
import math
import sys

# Config
LOCAL_CSV = 'results_ts/local.csv'
REMOTE_CSV = 'results_ts/remote.csv'
OUTPUT_SVG = 'prediction_plot.svg'
L_LOC = 94.8
L_REM = 192.0
DELTA_L = L_REM - L_LOC

# Fixed AOL Parameters (Provided by User)
AOL_A = 0.317760
AOL_B = 7.329282

# --- 1. Data Loading ---
def load_csv(filepath):
    data = {}
    try:
        with open(filepath, 'r') as f:
            for line in f:
                if line.startswith('#') or not line.strip(): continue
                parts = line.split(',')
                if len(parts) < 4: continue
                try:
                    ts = float(parts[0])
                    val = float(parts[1])
                    event = parts[3].strip()
                    if ts not in data: data[ts] = {}
                    data[ts][event] = val
                except ValueError: continue
    except FileNotFoundError:
        print(f"Error: {filepath} not found.")
        return {}
    
    sorted_ts = sorted(data.keys())
    result = []
    for ts in sorted_ts:
        row = data[ts]
        row['timestamp'] = ts
        result.append(row)
    return result

print("Loading data...")
local_data = load_csv(LOCAL_CSV)
remote_data = load_csv(REMOTE_CSV)
print(f"Loaded {len(local_data)} local, {len(remote_data)} remote samples.")

# --- 2. Preprocessing (Cum Sums) ---
def add_cumulative(data):
    cum_instr = 0.0
    for i, row in enumerate(data):
        instr = row.get('instructions', 0.0)
        cum_instr += instr
        row['cumulative_instructions'] = cum_instr
        if i > 0:
            row['interval_seconds'] = row['timestamp'] - data[i-1]['timestamp']
        else:
            row['interval_seconds'] = 0.1

add_cumulative(local_data)
add_cumulative(remote_data)

# --- 3. Alignment ---
local_x = [0.0] + [r['cumulative_instructions'] for r in local_data]
local_y = [0.0] + [r['timestamp'] for r in local_data]

def interpolate(x_vals, y_vals, x):
    low = 0
    high = len(x_vals) - 1
    if x <= x_vals[0]: return y_vals[0]
    if x >= x_vals[-1]: return y_vals[-1]
    
    while high - low > 1:
        mid = (low + high) // 2
        if x_vals[mid] <= x:
            low = mid
        else:
            high = mid
    
    x0, x1 = x_vals[low], x_vals[high]
    y0, y1 = y_vals[low], y_vals[high]
    if x1 == x0: return y0
    return y0 + (x - x0) * (y1 - y0) / (x1 - x0)

remote_aligned = []
for i in range(1, len(remote_data)):
    curr = remote_data[i]
    prev = remote_data[i-1]
    
    w_curr = curr['cumulative_instructions']
    w_prev = prev['cumulative_instructions']
    
    delta_w = w_curr - w_prev
    delta_t_rem = curr['timestamp'] - prev['timestamp']
    
    if delta_w <= 0 or delta_t_rem <= 0: continue
    
    t_loc_start = interpolate(local_x, local_y, w_prev)
    t_loc_end = interpolate(local_x, local_y, w_curr)
    delta_t_loc = t_loc_end - t_loc_start
    
    if delta_t_loc < 1e-9: continue
    
    slowdown = (delta_t_rem - delta_t_loc) / delta_t_loc
    
    cycles = curr.get('cycles', 0)
    stalls = curr.get('CYCLE_ACTIVITY.STALLS_L3_MISS', 0)
    a1 = curr.get('OFFCORE_REQUESTS_OUTSTANDING.CYCLES_WITH_DEMAND_DATA_RD', 0)
    a3 = curr.get('OFFCORE_REQUESTS.DEMAND_DATA_RD', 0)
    instr = curr.get('instructions', 0)
    ports = curr.get('EXE_ACTIVITY.2_PORTS_UTIL', 0)
    
    if cycles == 0: continue
    
    p = stalls / cycles
    aol = a1 / a3 if a3 > 0 else 0
    
    row = {
        'timestamp': curr['timestamp'],
        'Actual_Slowdown': slowdown,
        'P': p,
        'AOL': aol,
        'stalls_per_cycle': stalls / cycles,
        'ports_per_instr': ports / instr if instr > 0 else 0,
        'demand_per_cycle': a3 / cycles,
        'interval_seconds': delta_t_rem,
        'misses': a3
    }
    remote_aligned.append(row)

print(f"Aligned {len(remote_aligned)} samples.")

# --- 4. AOL Model Fitting (USING FIXED PARAMS) ---
print(f"Using Fixed AOL params: a={AOL_A}, b={AOL_B}")

for r in remote_aligned:
    if r['AOL'] > 0:
        denom = AOL_A + AOL_B / r['AOL']
        if denom == 0: denom = 1e-9
        k_pred = 1.0 / denom
        r['AOL_Pred'] = r['P'] * k_pred
    else:
        r['AOL_Pred'] = 0

# --- 5. ML Model (Linear Regression) ---
ml_X = [[1.0, r['stalls_per_cycle'], r['ports_per_instr'], r['demand_per_cycle']] for r in remote_aligned]
ml_Y = [r['Actual_Slowdown'] for r in remote_aligned]

split = len(ml_X) // 2
X_train = ml_X[:split]
y_train = ml_Y[:split]

def transpose(m):
    return list(map(list, zip(*m)))

def matmul(A, B):
    C = [[0 for _ in range(len(B[0]))] for _ in range(len(A))]
    for i in range(len(A)):
        for j in range(len(B[0])):
            for k in range(len(B)):
                C[i][j] += A[i][k] * B[k][j]
    return C

def inverse_3x3(m):
    n = len(m)
    M = [row[:] + [1 if i == j else 0 for j in range(n)] for i, row in enumerate(m)]
    for i in range(n):
        pivot = M[i][i]
        if abs(pivot) < 1e-10: return None 
        for j in range(2*n): M[i][j] /= pivot
        for k in range(n):
            if k != i:
                factor = M[k][i]
                for j in range(2*n): M[k][j] -= factor * M[i][j]
    return [row[n:] for row in M]

try:
    XT = transpose(X_train)
    XTX = matmul(XT, X_train)
    XTX_inv = inverse_3x3(XTX)
    if XTX_inv:
        XTy = matmul(XT, [[y] for y in y_train])
        weights = matmul(XTX_inv, XTy)
        weights = [w[0] for w in weights]
        print(f"ML Weights: {weights}")
        for i, r in enumerate(remote_aligned):
            x = ml_X[i]
            pred = sum(w*v for w,v in zip(weights, x))
            r['ML_Pred'] = pred
    else:
        print("ML Matrix Singular")
        for r in remote_aligned: r['ML_Pred'] = 0
except Exception as e:
    print(f"ML Training failed: {e}")
    for r in remote_aligned: r['ML_Pred'] = 0

# --- 6. Heuristic Model ---
total_stalls = sum(r.get('CYCLE_ACTIVITY.STALLS_L3_MISS', 0) for r in local_data)
total_cycles = sum(r.get('cycles', 0) for r in local_data)
total_misses_loc = sum(r.get('OFFCORE_REQUESTS.DEMAND_DATA_RD', 0) for r in local_data)
if len(local_data) > 1:
    total_time_loc_ns = (local_data[-1]['timestamp'] - local_data[0]['timestamp']) * 1e9
else:
    total_time_loc_ns = 1e9

freq = total_cycles / (total_time_loc_ns / 1e9) if total_time_loc_ns > 0 else 1
stall_time_ns = (total_stalls / freq) * 1e9 if freq > 0 else 0

if stall_time_ns > 0:
    mlp_avg = (total_misses_loc * L_LOC) / stall_time_ns
else:
    mlp_avg = 1.0
if mlp_avg < 1: mlp_avg = 1.0

alpha_naive = total_stalls / total_cycles if total_cycles > 0 else 0
alpha_min = alpha_naive / mlp_avg if mlp_avg > 0 else 0
if alpha_min > 1: alpha_min = 1.0

print(f"Heuristic: alpha={alpha_min:.4f}, MLP={mlp_avg:.4f}")

for r in remote_aligned:
    if (1 + r['Actual_Slowdown']) != 0:
        t_loc = r['interval_seconds'] / (1 + r['Actual_Slowdown'])
        misses = r['misses']
        term = (misses * alpha_min * DELTA_L) / (t_loc * 1e9)
        r['Heuristic_Pred'] = term
    else:
        r['Heuristic_Pred'] = 0

# --- 7. Stats & SVG Plot ---
remote_aligned = [r for r in remote_aligned if r['timestamp'] > 2.0]

def get_r2(act, pred):
    if not act: return 0
    mean_act = sum(act)/len(act)
    ss_tot = sum((y - mean_act)**2 for y in act)
    ss_res = sum((y - p)**2 for y, p in zip(act, pred))
    return 1 - (ss_res / ss_tot) if ss_tot > 0 else 0

y_act = [r['Actual_Slowdown'] for r in remote_aligned]
y_aol = [r['AOL_Pred'] for r in remote_aligned]
y_ml = [r['ML_Pred'] for r in remote_aligned]
y_heu = [r['Heuristic_Pred'] for r in remote_aligned]

print(f"AOL R2: {get_r2(y_act, y_aol):.4f}")
print(f"ML R2: {get_r2(y_act, y_ml):.4f}")
print(f"Heuristic R2: {get_r2(y_act, y_heu):.4f}")

width = 800
height = 400
padding = 40
min_x = min(r['timestamp'] for r in remote_aligned) if remote_aligned else 0
max_x = max(r['timestamp'] for r in remote_aligned) if remote_aligned else 1
min_y = min(min(y_act), min(y_aol), min(y_ml), min(y_heu)) if y_act else 0
max_y = max(max(y_act), max(y_aol), max(y_ml), max(y_heu)) if y_act else 1

if max_y == min_y: max_y += 0.1

def sx(val): return padding + (val - min_x) / (max_x - min_x) * (width - 2*padding)
def sy(val): return height - padding - (val - min_y) / (max_y - min_y) * (height - 2*padding)

svg_lines = []
svg_lines.append('<svg width="{}" height="{}" xmlns="http://www.w3.org/2000/svg">'.format(width, height))
svg_lines.append('<rect width="100%" height="100%" fill="white"/>')
svg_lines.append(f'<line x1="{padding}" y1="{height-padding}" x2="{width-padding}" y2="{height-padding}" stroke="black"/>')
svg_lines.append(f'<line x1="{padding}" y1="{padding}" x2="{padding}" y2="{height-padding}" stroke="black"/>')

def plot_line(data, key, color):
    pts = []
    for r in data:
        x = sx(r['timestamp'])
        y = sy(r[key])
        pts.append(f"{x:.1f},{y:.1f}")
    svg_lines.append(f'<polyline points="{" ".join(pts)}" fill="none" stroke="{color}" stroke-width="2"/>')

plot_line(remote_aligned, 'Actual_Slowdown', 'black')
plot_line(remote_aligned, 'AOL_Pred', 'blue')
plot_line(remote_aligned, 'ML_Pred', 'green')
plot_line(remote_aligned, 'Heuristic_Pred', 'orange')

svg_lines.append(f'<text x="{width-150}" y="30" fill="black">Actual</text>')
svg_lines.append(f'<rect x="{width-170}" y="20" width="10" height="10" fill="black"/>')
svg_lines.append(f'<text x="{width-150}" y="50" fill="blue">AOL</text>')
svg_lines.append(f'<rect x="{width-170}" y="40" width="10" height="10" fill="blue"/>')
svg_lines.append(f'<text x="{width-150}" y="70" fill="green">ML</text>')
svg_lines.append(f'<rect x="{width-170}" y="60" width="10" height="10" fill="green"/>')
svg_lines.append(f'<text x="{width-150}" y="90" fill="orange">Heuristic</text>')
svg_lines.append(f'<rect x="{width-170}" y="80" width="10" height="10" fill="orange"/>')
svg_lines.append('</svg>')

with open(OUTPUT_SVG, 'w') as f:
    f.write('\n'.join(svg_lines))

print(f"SVG Plot saved to {OUTPUT_SVG}")
