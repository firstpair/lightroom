"""Score every embedded photo and build the best-of lists.

Score = 0.4*z(aesthetic) + 0.4*z(personal taste) + your own catalog signals - junk penalty.
  aesthetic : LAION improved aesthetic predictor on CLIP ViT-L/14 (general "is this a beautiful photo")
  taste     : logistic regression on the same embeddings, trained on your picks/stars/Flickr uploads
              (out-of-fold predictions for the labelled photos, so they are not scored by a model that saw them)
  signals   : stars, pick flag, Flickr, other publishing, crop
  junk      : CLIP zero-shot probability of screenshot/document/receipt/slide/etc.
Writes scores.parquet and lists/*.csv.

Usage (from the BestShots data folder): bestshots_score.py. Needs meta.parquet, emb/chunk-*.npz and
models/aesthetic-l14.pth (LAION improved aesthetic predictor weights).
"""
import glob, os, numpy as np, pandas as pd, torch, open_clip
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import cross_val_predict

W_AES, W_TASTE, W_JUNK = 0.4, 0.4, 3.0
STAR = {1: 0.2, 2: 0.5, 3: 1.0, 4: 1.6, 5: 2.5}

meta = pd.read_parquet("meta.parquet").set_index("image")
parts = [np.load(f) for f in sorted(glob.glob("emb/chunk-*.npz"))]
emb = np.concatenate([p["emb"] for p in parts]).astype(np.float32)
img = np.concatenate([p["image"] for p in parts])
ok = np.concatenate([p["ok"] for p in parts]).astype(bool)
emb, img = emb[ok], img[ok]
m = meta.loc[img].reset_index()
print("photos scored:", len(m))

# 1. aesthetic head
sd = torch.load("models/aesthetic-l14.pth", map_location="cpu")
head = torch.nn.Sequential(torch.nn.Linear(768, 1024), torch.nn.Dropout(0.2), torch.nn.Linear(1024, 128),
                           torch.nn.Dropout(0.2), torch.nn.Linear(128, 64), torch.nn.Dropout(0.1),
                           torch.nn.Linear(64, 16), torch.nn.Linear(16, 1))
head.load_state_dict({k.replace("layers.", ""): v for k, v in sd.items()})
with torch.no_grad():
    m["aesthetic"] = head.eval()(torch.from_numpy(emb)).squeeze(1).numpy()

# 2. junk classes (zero-shot)
model, _, _ = open_clip.create_model_and_transforms("ViT-L-14-quickgelu", pretrained="openai")
tok = open_clip.get_tokenizer("ViT-L-14-quickgelu")
prompts = ["a photograph", "a beautiful photograph", "a portrait photo", "a landscape photo", "a street photo",
           "a screenshot", "a photo of a document", "a photo of a receipt", "a presentation slide",
           "a photo of a computer screen", "a photo of a whiteboard", "an accidental photo of the ground",
           "a completely black photo", "a very blurry photo"]
junk_idx = list(range(5, len(prompts)))
with torch.no_grad():
    t = model.encode_text(tok(prompts)).float()
    t = (t / t.norm(dim=-1, keepdim=True)).numpy()
logits = 100 * emb @ t.T
p = np.exp(logits - logits.max(1, keepdims=True)); p /= p.sum(1, keepdims=True)
m["junk"] = p[:, junk_idx].sum(1)

# 3. personal taste model
r = m.rating.fillna(0)
pos = (r >= 3) | (m.pick == 1) | (m.flickr > 0)
neg_strong = (m.pick == -1)
plain = (r == 0) & (m.pick == 0) & (m.npub == 0) & (m.cropped == 0) & (m.colorLabels.fillna("") == "")
rng = np.random.default_rng(0)
neg_idx = np.flatnonzero(plain.values)
neg_idx = rng.choice(neg_idx, size=min(len(neg_idx), 6 * int(pos.sum())), replace=False)
lab_idx = np.concatenate([np.flatnonzero(pos.values), np.flatnonzero(neg_strong.values), neg_idx])
y = np.concatenate([np.ones(pos.sum()), np.zeros(neg_strong.sum() + len(neg_idx))])
clf = LogisticRegression(C=0.5, max_iter=2000, class_weight="balanced")
oof = cross_val_predict(clf, emb[lab_idx], y, cv=5, method="decision_function")
clf.fit(emb[lab_idx], y)
taste = clf.decision_function(emb)
taste[lab_idx] = oof
m["taste"] = taste
from sklearn.metrics import roc_auc_score
print(f"taste model: {int(pos.sum())} positives, {len(y) - int(pos.sum())} negatives, out-of-fold AUC {roc_auc_score(y, oof):.3f}")
print(f"aesthetic alone AUC on same labels {roc_auc_score(y, m.aesthetic.values[lab_idx]):.3f}")

z = lambda s: (s - s.mean()) / s.std()
m["signals"] = (r.map(STAR).fillna(0) + 0.5 * (m.pick == 1) + 0.7 * (m.flickr > 0)
                + 0.2 * ((m.npub > 0) & (m.flickr == 0)) + 0.1 * (m.cropped > 0) - 1.5 * (m.pick == -1))
m["score"] = W_AES * z(m.aesthetic) + W_TASTE * z(m.taste) + m.signals - W_JUNK * m.junk
m["date"] = pd.to_datetime(m.captureTime.str[:19], errors="coerce", format="mixed")
np.save("emb_ok.npy", emb.astype(np.float16)); m[["image"]].to_parquet("emb_ok_index.parquet")
m.drop(columns=["spPath"]).to_parquet("scores.parquet")


# 4. lists with near-duplicate suppression (bursts/brackets of the same scene)
def dedupe_rank(order, limit):
    keep, kept_emb, kept_t = [], [], []
    for i in order:
        e, ti = emb[i], m.date.iat[i]
        if kept_emb:
            sims = np.stack(kept_emb) @ e
            close = np.array([(pd.notna(ti) and pd.notna(k) and abs((ti - k).total_seconds()) < 86400) for k in kept_t])
            if (sims > 0.97).any() or ((sims > 0.90) & close).any():
                continue
        keep.append(i); kept_emb.append(e); kept_t.append(ti)
        if len(keep) >= limit:
            break
    return keep


os.makedirs("lists", exist_ok=True)
cols = ["rank", "image", "score", "aesthetic", "taste", "signals", "junk", "rating", "pick", "flickr", "captureTime", "path"]
order = np.argsort(-m.score.values)
top = m.iloc[dedupe_rank(order[:60000], 5000)].reset_index(drop=True)
top["rank"] = np.arange(1, len(top) + 1)
for n in (10, 100, 1000, 3000, 5000):
    top.head(n)[cols].to_csv(f"lists/top-{n}.csv", index=False)
d = m[m.date.notna() & (m.date.dt.year >= 1990)].copy()
for name, key in (("daily", d.date.dt.date), ("monthly", d.date.dt.to_period("M")), ("yearly", d.date.dt.year)):
    best = d.loc[d.groupby(key).score.idxmax()].sort_values("date")
    best.assign(rank=range(1, len(best) + 1))[cols].to_csv(f"lists/best-{name}.csv", index=False)
    print(name, len(best))
print(top.head(20)[["rank", "score", "aesthetic", "taste", "signals", "rating", "captureTime", "path"]].to_string())
