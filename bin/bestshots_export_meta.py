"""Read-only export of per-photo catalog signals from the live Classic catalog.

Usage (from the BestShots data folder): bestshots_export_meta.py /path/Catalog.lrcat
Writes meta.parquet in the current folder. The Smart Previews folder is taken to be "<Catalog> Smart Previews.lrdata"
beside the catalog."""
import sqlite3, os, sys, pandas as pd

CAT = os.path.abspath(os.path.expanduser(sys.argv[1]))
SP = CAT[: -len(".lrcat")] + " Smart Previews.lrdata"

c = sqlite3.connect(f"file:{CAT}?mode=ro", uri=True)
c.execute("pragma query_only=1")

df = pd.read_sql("""
select i.id_local image, i.masterImage, i.rootFile, f.id_global fileUuid,
       i.captureTime, i.rating, i.pick, i.colorLabels, i.fileFormat,
       i.fileWidth, i.fileHeight,
       rf.absolutePath || fo.pathFromRoot || f.baseName || '.' || f.extension path
from Adobe_images i
join AgLibraryFile f on f.id_local=i.rootFile
join AgLibraryFolder fo on fo.id_local=f.folder
join AgLibraryRootFolder rf on rf.id_local=fo.rootFolder
""", c)

pub = pd.read_sql("""
select pi.image, max(p.name='Flickr photostream') flickr, count(*) npub
from AgLibraryPublishedCollectionImage pi join AgLibraryPublishedCollection p on p.id_local=pi.collection
group by pi.image""", c)
crop = pd.read_sql("""
select image, (croppedWidth is not null and croppedWidth!='uncropped') cropped, hasDevelopAdjustmentsEx adj
from Adobe_imageDevelopSettings""", c)
kw = pd.read_sql("select image, count(*) nkw from AgLibraryKeywordImage group by image", c)
c.close()

df = df.merge(pub, on="image", how="left").merge(crop, on="image", how="left").merge(kw, on="image", how="left")
for col in ("flickr", "npub", "nkw", "cropped"):
    df[col] = df[col].fillna(0).astype(int)
df["spPath"] = [f"{SP}/{u[0]}/{u[:4]}/{u}.dng" for u in df.fileUuid]
df["hasSP"] = [os.path.exists(p) for p in df.spPath]
df.to_parquet("meta.parquet")
print(len(df), df.hasSP.sum(), (df.masterImage.notna()).sum())
