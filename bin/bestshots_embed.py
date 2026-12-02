"""CLIP ViT-L/14 embeddings of the edited 256-px render inside each Smart Preview.

Read-only on the Smart Previews. Resumable: writes emb/chunk-NNNNN.npz per 4096 photos.
Usage (from the BestShots data folder): bestshots_embed.py [--reverse] [--sp-root DIR] [--batch N] [--fp32] [--check-cpu]
Two machines share the work: one walks the chunks forward, the other backward. Before starting a chunk a
worker creates emb/claim-NNNNN; claims and results are synced between machines, and both skip anything
already claimed or done.
"""
import io, os, sys, time, numpy as np, pandas as pd, torch, tifffile, open_clip
from PIL import Image

CHUNK = 4096
os.makedirs("emb", exist_ok=True)
meta = pd.read_parquet("meta.parquet")
REVERSE = "--reverse" in sys.argv
SP_ROOT = sys.argv[sys.argv.index("--sp-root") + 1] if "--sp-root" in sys.argv else None
# order.parquet fixes the processing order: photos with an explicit taste signal first, then the rest at random.
todo = pd.read_parquet("order.parquet").merge(meta, on="image", how="left")
if SP_ROOT:
    todo["spPath"] = [SP_ROOT + p.split("Smart Previews.lrdata", 1)[1] for p in todo.spPath]

ROT = {3: Image.ROTATE_180, 6: Image.ROTATE_270, 8: Image.ROTATE_90}


def load(path):
    with open(path, "rb") as fh, tifffile.TiffFile(fh) as tf:
        p = tf.pages[0]
        orient = p.tags.get(274)
        off, n = p.dataoffsets[0], p.databytecounts[0]
        fh.seek(off)
        im = Image.open(io.BytesIO(fh.read(n))).convert("RGB")
    if orient and orient.value in ROT:
        im = im.transpose(ROT[orient.value])
    return im


class DS(torch.utils.data.Dataset):
    def __init__(self, rows, pre):
        self.rows, self.pre = rows, pre

    def __len__(self):
        return len(self.rows)

    def __getitem__(self, i):
        r = self.rows.iloc[i]
        try:
            im = load(r.spPath)
            return self.pre(im), int(r.image), im.width, im.height, 1
        except Exception:
            return torch.zeros(3, 224, 224), int(r.image), 0, 0, 0


BATCH = int(sys.argv[sys.argv.index("--batch") + 1]) if "--batch" in sys.argv else 128
HALF = "--fp32" not in sys.argv
# An AMD Vega 64 returns wrong embeddings under MPS for batches >= 64 (torch 2.2.2): every chunk
# re-embeds its first 4 photos on the CPU and stops the run if they differ.
CHECK = "--check-cpu" in sys.argv


def main():
    model, _, pre = open_clip.create_model_and_transforms("ViT-L-14-quickgelu", pretrained="openai")
    cpu_model = None
    if CHECK:
        import copy
        cpu_model = copy.deepcopy(model).eval()
    dev = "mps"
    model = (model.to(dev).half() if HALF else model.to(dev)).eval()
    dtype = torch.float16 if HALF else torch.float32
    starts = list(range(0, len(todo), CHUNK))
    for start in (reversed(starts) if REVERSE else starts):
        n = start // CHUNK
        out = f"emb/chunk-{n:05d}.npz"
        if os.path.exists(out):
            continue
        try:
            os.close(os.open(f"emb/claim-{n:05d}", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            continue
        rows = todo.iloc[start : start + CHUNK]
        dl = torch.utils.data.DataLoader(DS(rows, pre), batch_size=BATCH, num_workers=8)
        E, I, W, H, OK = [], [], [], [], []
        t = time.time()
        with torch.no_grad():
            for b, (x, ids, w, h, ok) in enumerate(dl):
                e = model.encode_image(x.to(dev, dtype))
                e = e / e.norm(dim=-1, keepdim=True)
                if cpu_model is not None and b == 0:
                    c = cpu_model.encode_image(x[:4]).float()
                    c = c / c.norm(dim=-1, keepdim=True)
                    cos = (c * e[:4].float().cpu()).sum(1)
                    if (cos[ok[:4].bool()] < 0.995).any():
                        os.remove(f"emb/claim-{n:05d}")
                        sys.exit(f"GPU/CPU mismatch in chunk {n}: {cos.tolist()}")
                E.append(e.float().cpu().numpy().astype(np.float16))
                I.append(ids.numpy()); W.append(w.numpy()); H.append(h.numpy()); OK.append(ok.numpy())
        np.savez(out + ".tmp.npz", emb=np.concatenate(E), image=np.concatenate(I),
                 w=np.concatenate(W), h=np.concatenate(H), ok=np.concatenate(OK))
        os.replace(out + ".tmp.npz", out)
        print(f"{start + len(rows)}/{len(todo)} {len(rows) / (time.time() - t):.0f} img/s", flush=True)


if __name__ == "__main__":
    main()
