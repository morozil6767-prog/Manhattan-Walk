#!/usr/bin/env python3
"""
fetch_assets.py - download the CC0 assets that Manhattan Walk (M1 / M2) loads.

It asks the public Poly Haven API which files really exist and downloads those,
instead of guessing file paths. Standard library only (Python 3.8+), no installs.

Run it from the folder that contains index.html:

    python3 fetch_assets.py                    # 2K textures + 2K HDRIs -> ./assets
    python3 fetch_assets.py --list             # show what it would download, download nothing
    python3 fetch_assets.py --tex-res 4k --hdri-res 4k
    python3 fetch_assets.py --bulk             # + facade detail textures (brick/stone/plaster/concrete) for M9
    python3 fetch_assets.py --car-kit ~/Downloads/kenney_car-kit.zip

What it fetches (all Poly Haven, CC0):
    assets/textures/pbr/asphalt_{diff,rough,nor}.jpg     (M2 road)
    assets/textures/pbr/sidewalk_{diff,rough,nor}.jpg    (M2 sidewalk)
    assets/hdri/{dawn,day,overcast,night}.hdr            (M1 sky lighting)

--bulk adds assets/textures/facade/{brick,stone_warm,plaster,concrete,stone_dark}_{diff,rough}.jpg
and a manifest.json; the M9 module in index.html uses them to add real material detail to buildings.
(At 2K these use roughly 130 MB of GPU memory in the game; use --bulk-res 1k on weaker GPUs.)

--car-kit unpacks taxi/sedan/suv/police/truck .glb from a Kenney Car Kit zip (CC0)
that you downloaded yourself from https://kenney.nl/assets/car-kit into assets/models/.

Anything missing is skipped by the game, which falls back to its procedural look.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile

API_BASE = "https://api.polyhaven.com"
UA = "ManhattanWalk-asset-fetch/1.0 (personal game project)"

# Preferred Poly Haven asset ids are tried first; if one does not exist (or lacks a
# needed map) the script falls back to any asset whose id matches `pattern`.
TEXTURES = {
    "asphalt": dict(preferred=["asphalt_02", "asphalt_04", "asphalt_01", "asphalt_05"],
                    pattern=r"asphalt"),
    "sidewalk": dict(preferred=["concrete_pavement", "concrete_pavement_02"],
                     pattern=r"pavement|paving|sidewalk"),
}
# output suffix -> accepted key names in the Poly Haven /files JSON (first match wins)
MAPS = [
    ("diff", ["Diffuse", "diff", "Color", "Albedo"]),
    ("rough", ["Rough", "Roughness"]),
    ("nor", ["nor_gl", "Normal"]),   # OpenGL-style normals, what three.js expects
]
HDRIS = {
    "dawn": dict(preferred=["kiara_1_dawn"], pattern=r"dawn|sunrise"),
    "day": dict(preferred=["kloofendal_48d_partly_cloudy_puresky"],
                pattern=r"partly_cloudy|clear_sky|puresky|sunny",
                exclude=r"overcast|night|dawn|dusk|sunset|sunrise"),
    "overcast": dict(preferred=["overcast_soil_puresky", "kloofendal_overcast_puresky"],
                     pattern=r"overcast"),
    "night": dict(preferred=["dikhololo_night", "satara_night"], pattern=r"night"),
}
# Facade detail sets used by the M9 module (diffuse + roughness only). tile_m is how many
# metres one texture repeat covers in the game.
BULK = {
    "brick": dict(preferred=["brick_wall_001", "brick_wall_005", "red_brick"], pattern=r"brick", tile_m=2.0),
    "stone_warm": dict(preferred=["sandstone_brick", "rock_wall_08", "stone_wall"], pattern=r"sandstone|stone_wall|limestone|rock_wall", tile_m=3.0),
    "plaster": dict(preferred=["beige_wall_001", "plaster_wall", "painted_plaster_wall"], pattern=r"plaster|stucco|beige_wall|painted_wall", tile_m=3.0),
    "concrete": dict(preferred=["concrete_wall_001", "concrete_wall_003", "concrete_wall_004"], pattern=r"concrete_wall|concrete_slab", tile_m=3.0),
    "stone_dark": dict(preferred=["slate_floor", "rock_wall_02", "dark_stone_wall"], pattern=r"slate|basalt|granite|dark_stone|rock_wall", tile_m=3.0),
}
CAR_KIT_WANTED = ["taxi", "sedan", "suv", "police", "truck"]


def log(*a):
    print(*a, flush=True)


def http_get(url, retries=3, timeout=60):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # network errors, HTTP errors, timeouts
            last = e
            if isinstance(e, urllib.error.HTTPError) and e.code in (400, 401, 403, 404):
                break  # retrying will not help
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("%s -> %s" % (url, last))


def api_json(base, path):
    return json.loads(http_get(base.rstrip("/") + path).decode("utf-8"))


def ci_get(d, names):
    """Case-insensitive dict lookup over several candidate key names."""
    if not isinstance(d, dict):
        return None
    low = {str(k).lower(): v for k, v in d.items()}
    for n in names:
        if n.lower() in low:
            return low[n.lower()]
    return None


def res_value(k):
    m = re.fullmatch(r"(\d+)k", str(k).lower())
    return int(m.group(1)) if m else None


def pick_file(files, kinds, res, fmts):
    """Return {url, md5, size, res, fmt} for the wanted map, nearest resolution to `res`."""
    node = ci_get(files, kinds)
    if not isinstance(node, dict):
        return None
    want = res_value(res)
    avail = [k for k in node if res_value(k) is not None]

    def order(k):
        v = res_value(k)
        if v == want:
            return (0, 0)
        if v < want:
            return (1, -v)   # nearest lower first
        return (2, v)        # then nearest higher
    avail.sort(key=order)
    for r in avail:
        for f in fmts:
            leaf = ci_get(node[r], [f])
            if isinstance(leaf, dict) and leaf.get("url"):
                return dict(url=leaf["url"], md5=leaf.get("md5"), size=leaf.get("size"), res=r, fmt=f)
    return None


def haystack(i, info):
    """id plus (when the API gives them) the display name and category/tag words."""
    parts = [i]
    if isinstance(info, dict):
        if isinstance(info.get("name"), str):
            parts.append(info["name"].lower().replace(" ", "_"))
        for key in ("categories", "tags"):
            v = info.get(key)
            if isinstance(v, list):
                parts += [str(x).lower().replace(" ", "_") for x in v]
    return " ".join(parts)


def candidates(listing, spec):
    out = [i for i in spec["preferred"] if i in listing]
    rx = re.compile(spec["pattern"])
    ex = re.compile(spec["exclude"]) if spec.get("exclude") else None
    for i in sorted(listing):
        h = haystack(i, listing[i])
        if i not in out and rx.search(h) and not (ex and ex.search(i)):
            out.append(i)
    return out


def md5_of(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest, md5=None):
    """Download to dest (via .part), verify md5 when the API gave one. Returns 'skipped'/'ok'."""
    if md5 and os.path.exists(dest) and md5_of(dest) == md5:
        return "skipped"
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    part = dest + ".part"
    for attempt in range(2):
        data = http_get(url, timeout=120)
        with open(part, "wb") as f:
            f.write(data)
        if not md5 or hashlib.md5(data).hexdigest() == md5:
            os.replace(part, dest)
            return "ok"
        log("   md5 mismatch for %s (attempt %d)" % (os.path.basename(dest), attempt + 1))
    if os.path.exists(part):
        os.remove(part)
    raise RuntimeError("md5 mismatch after retry: " + url)


def plan_textures(base, listing, res, specs=None, maps=None, folder="textures/pbr"):
    plan = []  # (dest_rel, url, md5, asset_id, res)
    specs = specs or TEXTURES
    maps = maps or MAPS
    for slot, spec in specs.items():
        chosen = None
        seen = []
        for cid in candidates(listing, spec):
            try:
                files = api_json(base, "/files/" + cid)
            except Exception as e:
                log("   skip %s: %s" % (cid, e))
                continue
            seen = sorted(files) if isinstance(files, dict) else [type(files).__name__]
            picks = {}
            for suffix, kinds in maps:
                p = pick_file(files, kinds, res, ["jpg"])
                if not p:
                    break
                picks[suffix] = p
            if len(picks) == len(maps):
                chosen = (cid, picks)
                break
            log("   skip %s: missing a needed jpg map (%s)" % (cid, ", ".join(sorted(set(s for s, _ in maps) - set(picks)))))
        if not chosen:
            raise RuntimeError("no usable Poly Haven texture found for '%s' (last /files reply had keys: %s)" % (slot, ", ".join(seen) or "none"))
        cid, picks = chosen
        for suffix, p in picks.items():
            plan.append(("%s/%s_%s.jpg" % (folder, slot, suffix), p["url"], p["md5"], cid, p["res"]))
    return plan


def plan_bulk(base, listing, res):
    """Facade detail sets. A kind that cannot be found is skipped (M9 just uses the others)."""
    plan, kinds = [], {}
    for slot, spec in BULK.items():
        try:
            part = plan_textures(base, listing, res, specs={slot: spec},
                                 maps=[m for m in MAPS if m[0] in ("diff", "rough")], folder="textures/facade")
        except Exception as e:
            log("   bulk: skipping '%s' (%s)" % (slot, str(e).split(" (last")[0]))
            continue
        plan += part
        kinds[slot] = dict(diff="%s_diff.jpg" % slot, rough="%s_rough.jpg" % slot, tile_m=spec["tile_m"], source=part[0][3])
    return plan, kinds


def plan_hdris(base, listing, res):
    plan = []
    for slot, spec in HDRIS.items():
        chosen = None
        seen = []
        for cid in candidates(listing, spec):
            try:
                files = api_json(base, "/files/" + cid)
            except Exception as e:
                log("   skip %s: %s" % (cid, e))
                continue
            seen = sorted(files) if isinstance(files, dict) else [type(files).__name__]
            p = pick_file(files, ["hdri"], res, ["hdr"])
            if p:
                chosen = (cid, p)
                break
            log("   skip %s: no .hdr file" % cid)
        if not chosen:
            raise RuntimeError("no usable Poly Haven HDRI found for '%s' (last /files reply had keys: %s)" % (slot, ", ".join(seen) or "none"))
        cid, p = chosen
        plan.append(("hdri/%s.hdr" % slot, p["url"], p["md5"], cid, p["res"]))
    return plan


def import_car_kit(zip_path, out_dir, manifest):
    got = 0
    with zipfile.ZipFile(zip_path) as z:
        glbs = [n for n in z.namelist() if n.lower().endswith(".glb")]
        for want in CAR_KIT_WANTED:
            m = [n for n in glbs if os.path.basename(n).lower() == want + ".glb"]
            if not m:
                log("   car kit: '%s.glb' not found. GLBs in the zip include: %s" % (
                    want, ", ".join(sorted(set(os.path.basename(n) for n in glbs))[:12]) or "(none)"))
                continue
            dest = os.path.join(out_dir, "models", want + ".glb")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "wb") as f:       # fixed destination: nothing is extracted by zip path
                f.write(z.read(m[0]))
            manifest["models/%s.glb" % want] = dict(source="Kenney Car Kit", page="https://kenney.nl/assets/car-kit",
                                                    license="CC0 1.0")
            log("   car kit: %s -> %s" % (m[0], dest))
            got += 1
    return got


def write_licenses(out_dir, manifest):
    mpath = os.path.join(out_dir, ".fetch_manifest.json")
    old = {}
    if os.path.exists(mpath):
        try:
            old = json.load(open(mpath))
        except Exception:
            old = {}
    old.update(manifest)
    json.dump(old, open(mpath, "w"), indent=1, sort_keys=True)
    lines = ["# Asset licenses (written by fetch_assets.py)", "",
             "| File | Source | License |", "|---|---|---|"]
    for k in sorted(old):
        v = old[k]
        lines.append("| assets/%s | [%s](%s) | %s |" % (k, v["source"], v["page"], v["license"]))
    open(os.path.join(out_dir, "ASSET_LICENSES.md"), "w").write("\n".join(lines) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Download Manhattan Walk's CC0 Poly Haven assets.")
    ap.add_argument("--out", default="assets", help="assets folder (default ./assets)")
    ap.add_argument("--tex-res", default="2k", help="texture resolution: 1k, 2k, 4k ... (default 2k)")
    ap.add_argument("--hdri-res", default="2k", help="HDRI resolution: 1k, 2k, 4k ... (default 2k)")
    ap.add_argument("--list", action="store_true", help="show the plan and download nothing")
    ap.add_argument("--skip-textures", action="store_true")
    ap.add_argument("--skip-hdri", action="store_true")
    ap.add_argument("--bulk", action="store_true", help="also fetch facade detail textures for the M9 module")
    ap.add_argument("--bulk-res", default="2k", help="resolution for --bulk textures (default 2k)")
    ap.add_argument("--car-kit", metavar="ZIP", help="unpack taxi/sedan/suv/police/truck .glb from a Kenney Car Kit zip")
    ap.add_argument("--api-base", default=API_BASE, help=argparse.SUPPRESS)
    a = ap.parse_args(argv)

    for r in (a.tex_res, a.hdri_res, a.bulk_res):
        if res_value(r) is None:
            ap.error("resolution must look like 1k, 2k, 4k (got %r)" % r)

    plan, manifest, failed, bulk_kinds = [], {}, 0, {}
    try:
        tex_listing = None
        if not a.skip_textures or a.bulk:
            log("Looking up textures on Poly Haven ...")
            tex_listing = api_json(a.api_base, "/assets?t=textures")
        if not a.skip_textures:
            plan += plan_textures(a.api_base, tex_listing, a.tex_res.lower())
        if a.bulk:
            bplan, bulk_kinds = plan_bulk(a.api_base, tex_listing, a.bulk_res.lower())
            if not bplan:
                raise RuntimeError("no facade textures could be resolved for --bulk")
            plan += bplan
        if not a.skip_hdri:
            log("Looking up HDRIs on Poly Haven ...")
            plan += plan_hdris(a.api_base, api_json(a.api_base, "/assets?t=hdris"), a.hdri_res.lower())
    except Exception as e:
        log("\nERROR: could not complete the Poly Haven lookup: %s" % e)
        log("Check your internet connection / firewall (needs https://api.polyhaven.com and https://dl.polyhaven.org).")
        return 2

    log("\nPlan:")
    for rel, url, md5, cid, res in plan:
        log("  assets/%-28s <- %s (%s)" % (rel, cid, res))
    if a.list:
        for rel, url, md5, cid, res in plan:
            log("    " + url)
        log("\n--list: nothing downloaded.")
        return 0

    log("\nDownloading ...")
    for rel, url, md5, cid, res in plan:
        dest = os.path.join(a.out, rel)
        try:
            state = download(url, dest, md5)
            log("  %-8s %s (%.1f MB)" % (state, dest, os.path.getsize(dest) / 1e6))
            manifest[rel] = dict(source="Poly Haven: " + cid, page="https://polyhaven.com/a/" + cid, license="CC0 1.0")
        except Exception as e:
            failed += 1
            log("  FAILED   %s: %s" % (dest, e))

    if bulk_kinds:
        ok_kinds = {k: v for k, v in bulk_kinds.items()
                    if all(os.path.exists(os.path.join(a.out, "textures/facade", v[m])) for m in ("diff", "rough"))}
        os.makedirs(os.path.join(a.out, "textures/facade"), exist_ok=True)
        with open(os.path.join(a.out, "textures/facade/manifest.json"), "w") as f:
            json.dump({"kinds": ok_kinds}, f, indent=1, sort_keys=True)
        log("\nWrote %s (%d facade kinds)" % (os.path.join(a.out, "textures/facade/manifest.json"), len(ok_kinds)))

    if a.car_kit:
        log("\nImporting Kenney Car Kit ...")
        try:
            import_car_kit(a.car_kit, a.out, manifest)
        except Exception as e:
            failed += 1
            log("  FAILED car kit import: %s" % e)

    if manifest:
        write_licenses(a.out, manifest)
        log("\nWrote %s" % os.path.join(a.out, "ASSET_LICENSES.md"))

    log("\nStill manual (the game falls back to procedural versions without them):")
    log("  assets/models/ingenuity.glb   - NASA 3D Resources (public domain)")
    log("  assets/characters/char_male.glb, char_female.glb, char_guard.glb - rigged CC0 character models")
    if not a.car_kit:
        log("  assets/models/{taxi,sedan,suv,police,truck}.glb - re-run with --car-kit <Kenney Car Kit zip>")
    log("\nDone with %d failure(s)." % failed)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
