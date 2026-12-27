"""Build projects from what is actually loaded in the AMS, instead of from a fixed filament list in the template.

The template keeps the printer, process and plate. Its filament slots are overwritten with Bambu's own profile for
each loaded spool (matched by the tray's filament id, for the template's printer + nozzle), in the spool's colour,
mapped to the nozzle that spool's AMS feeds. Objects ask for a material in words ("PETG Basic", "PETG green",
"support for PLA") or name a spool directly; when nothing loaded fits, the error says what to load and where.

Tray ids (as the firmware and ams_mapping use them): AMS n slot s -> n*4 + s-1; AMS HT (id 128+) -> its id.
"""
import re
from . import env, presets, printer, catalog
from .preflight import colour_distance

NOZZLE_NUM = {"left": 1, "right": 2}

COLOURS = {
    "black": "#000000", "white": "#FFFFFF", "grey": "#8E9089", "gray": "#8E9089", "silver": "#A6A9AA",
    "red": "#C12E1F", "orange": "#FF6A13", "yellow": "#F4EE2A", "green": "#00AE42", "lime": "#BECF00",
    "blue": "#0A2989", "navy": "#0C2340", "cyan": "#0086D6", "light blue": "#61B0FF", "purple": "#5E43B7",
    "pink": "#F55A74", "magenta": "#EC008C", "brown": "#7C4B00", "beige": "#F7E6DE", "gold": "#E4BD68",
    "olive": "#748C45", "teal": "#00A3A1", "transparent": "#FFFFFF00", "clear": "#FFFFFF00",
    "natural": "#FFFFFF00", "jade white": "#FFFFFF", "charcoal": "#3A3A3A",
}
COLOUR_NEAR = 110          # max RGB distance to call a loaded spool "the colour asked for"


# ---------------------------------------------------------------------------- what is loaded
def tray_id(ams, slot):
    ams = int(ams)
    return ams if ams >= 128 else ams * 4 + int(slot) - 1


def loaded_trays(status=None, name=None):
    """Loaded AMS trays: [{ams, slot, tray_id, nozzle, filament_id, type, name, color, remain_pct}]."""
    st = status if status is not None else printer.status(name=name)
    out = []
    for u in st.get("ams") or []:
        for t in u.get("trays") or []:
            if t.get("empty") or not (t.get("filament_id") or t.get("type")):
                continue
            out.append({"ams": int(u["id"]), "slot": int(t["slot"]), "tray_id": tray_id(u["id"], t["slot"]),
                        "nozzle": u.get("nozzle"), "filament_id": t.get("filament_id"), "type": t.get("type"),
                        "name": t.get("name"), "color": (t.get("color") or "")[:7] or None,
                        "remain_pct": t.get("remain_pct")})
    return out


def where_label(t):
    unit = "AMS HT" if t["ams"] >= 128 else f"AMS {t['ams'] + 1}"
    return f"{unit} slot {t['slot']}" if t["ams"] < 128 else unit


# ---------------------------------------------------------------------------- matching profiles
def preset_for(filament_id, printer_preset, type_=None, name=None):
    """The instantiable system filament profile for a tray: same filament id, compatible with the printer preset.
    Falls back to the 'Generic <type>' profile when the spool has no Bambu id (third-party, no RFID)."""
    idx = presets.index()
    cands = []
    for n, e in idx.by_name.items():
        if e["kind"] != "filament" or e["data"].get("instantiation") == "false":
            continue
        try:
            f = idx.flatten(n)
        except env.ToolError:
            continue
        cp = f.get("compatible_printers") or []
        if cp and printer_preset not in cp:
            continue
        if filament_id and f.get("filament_id") == filament_id:
            cands.append((0 if e["system"] else 1, len(n), n))
    if not cands and type_:
        for n, e in idx.by_name.items():
            if e["kind"] != "filament" or not e["system"] or e["data"].get("instantiation") == "false":
                continue
            if not n.lower().startswith(f"generic {type_.lower()} @"):
                continue
            f = idx.flatten(n)
            cp = f.get("compatible_printers") or []
            if not cp or printer_preset in cp:
                cands.append((2, len(n), n))
    if not cands:
        return None
    cands.sort()
    return cands[0][2]


def _flat_filament_keys(flat):
    for k, v in flat.items():
        if k in presets.COMPARE_IGNORE:
            continue
        o = catalog.get(k)
        if o is None:
            continue
        kind = o.get("kind")
        kinds = [kind] if isinstance(kind, str) else (kind or [])
        if "filament" in kinds:
            yield k, v


def load_filament_preset(cfg, slot, preset_name, colour=None):
    """Put a whole filament profile into project filament `slot` (1-based), as Studio does when you pick it."""
    from . import projects as P
    P._ensure_lists(cfg)
    n = P.n_filaments(cfg)
    if not 1 <= slot <= n:
        raise env.ToolError(f"filament slot {slot} out of range 1..{n}")
    idx = presets.index()
    flat = idx.flatten(preset_name)
    written = 0
    for k, v in _flat_filament_keys(flat):
        cur = cfg.get(k)
        if not isinstance(cur, list):
            continue
        blk = P._filament_block(cfg, k, slot)
        if not blk:
            continue
        vals = v if isinstance(v, list) else [v]
        if not vals:
            continue
        for j, i in enumerate(blk):
            x = vals[j] if j < len(vals) else vals[-1]
            cur[i] = str(int(x)) if isinstance(x, float) and x.is_integer() else str(x)
        written += 1
    ids = list(P._as_list(cfg.get("filament_settings_id") or [""] * n))
    ids += [""] * (n - len(ids))
    ids[slot - 1] = preset_name
    cfg["filament_settings_id"] = ids
    if isinstance(cfg.get("filament_ids"), list) and len(cfg["filament_ids"]) == n:
        cfg["filament_ids"][slot - 1] = flat.get("filament_id", "")
    if colour and isinstance(cfg.get("filament_colour"), list):
        cfg["filament_colour"][slot - 1] = colour.upper()
    if isinstance(cfg.get("inherits_group"), list) and len(cfg["inherits_group"]) > slot:
        cfg["inherits_group"][slot] = "" if idx.by_name[preset_name]["system"] else (idx.system_ancestor(preset_name) or "")
    P._set_diff_list(cfg, slot, [])
    return written


# ---------------------------------------------------------------------------- asking for a material in words
def _split_request(text):
    s = " " + re.sub(r"\s+", " ", str(text or "").lower()) + " "
    colour = None
    for cname in sorted(COLOURS, key=len, reverse=True):
        if f" {cname} " in s:
            colour = cname
            s = s.replace(f" {cname} ", " ")
            break
    words = [w for w in re.split(r"[^a-z0-9+\-]+", s) if w and w not in ("bambu", "the", "filament", "spool", "in")]
    return words, colour


def match(request, spools):
    """Rank loaded spools for a request. Returns (best or None, colour_ok, ranked list)."""
    words, colour = _split_request(request)
    ranked = []
    for sp in spools:
        hay = f"{sp.get('name') or ''} {sp.get('type') or ''} {sp.get('preset') or ''}".lower()
        hit = sum(1 for w in words if w in hay)
        if words and hit == 0:
            continue
        exact_type = any(w == (sp.get("type") or "").lower() for w in words)
        dist = colour_distance(COLOURS[colour][:7], sp.get("color")) if colour else 0
        ranked.append(((-(hit == len(words)), -hit, -exact_type, dist, -(sp.get("remain_pct") or 0)), sp, dist))
    ranked.sort(key=lambda r: r[0])
    if not ranked:
        return None, False, []
    best = ranked[0]
    colour_ok = (colour is None) or best[2] <= COLOUR_NEAR
    if colour and not colour_ok:              # a same-material spool in the right colour beats the first match
        for r in ranked:
            if r[0][0] == best[0][0] and r[2] <= COLOUR_NEAR:
                best, colour_ok = r, True
                break
    return best[1], colour_ok, [r[1] for r in ranked]


# ---------------------------------------------------------------------------- the spool table
def spools(template, printer_name=None, status=None):
    """Loaded spools with the profile each will slice with and the nozzle it feeds."""
    from . import projects as P
    cfg = P.load_template(template)
    pp = cfg.get("printer_settings_id", "")
    out = []
    for t in loaded_trays(status, printer_name):
        t = dict(t, where=where_label(t))
        t["preset"] = preset_for(t["filament_id"], pp, t["type"], t["name"])
        if not t["preset"]:
            t["problem"] = f"no profile for {t['type']} ({t['filament_id']}) on {pp}"
        out.append(t)
    return {"printer_preset": pp, "spools": out,
            "feeds": _feeds(status, printer_name)}


def _feeds(status=None, name=None):
    st = status if status is not None else printer.status(name=name)
    return {("AMS HT" if int(u["id"]) >= 128 else f"AMS {int(u['id']) + 1}"): u.get("nozzle")
            for u in st.get("ams") or []}


def apply_to_config(cfg, objects, support=None, support_interface=None, printer_name=None, status=None):
    """Overwrite the template's filament slots with the loaded spools and point objects/support at them.
    objects: list of object specs; each may have 'material' (words) or 'spool' ({ams, slot} with ams 1-based as
    printed on the unit, or 'HT'). Returns (report, problems)."""
    st = status if status is not None else printer.status(name=printer_name)
    pp = cfg.get("printer_settings_id", "")
    from . import projects as P
    n = P.n_filaments(cfg)
    trays = loaded_trays(st)
    for t in trays:
        t["where"] = where_label(t)
        t["preset"] = preset_for(t["filament_id"], pp, t["type"], t["name"])
    usable = [t for t in trays if t["preset"]]
    feeds = _feeds(st)
    problems, chosen = [], {}

    def pick(req, what):
        if isinstance(req, dict):                       # explicit spool
            a = str(req.get("ams", "1")).upper()
            ams = 128 if a in ("HT", "128") else int(a) - 1
            slot = int(req.get("slot") or 1)
            hit = [t for t in usable if t["ams"] == ams and (ams >= 128 or t["slot"] == slot)]
            if not hit:
                problems.append(f"{what}: nothing loaded at {req}")
                return None
            return hit[0]
        sp, colour_ok, ranked = match(req, usable)
        if sp is None:
            loaded = ", ".join(f"{t['name'] or t['type']} {t['color']} in {t['where']} ({t['nozzle']} nozzle)"
                               for t in usable) or "nothing"
            problems.append(f"{what}: no loaded spool matches '{req}'. Loaded: {loaded}. Load it in "
                            + " or ".join(f"{u} (feeds the {nz} nozzle)" for u, nz in feeds.items()))
            return None
        if not colour_ok:
            _, colour = _split_request(req)
            problems.append(f"{what}: '{req}' asked for {colour}, the closest loaded is {sp['name'] or sp['type']} "
                            f"{sp['color']} in {sp['where']}: confirm it, or load {colour}")
        return sp

    reqs = []
    for i, o in enumerate(objects):
        label = f"object {o.get('name') or o.get('file') or i + 1}"
        if o.get("material") or o.get("spool"):
            reqs.append((label, o.get("spool") or o["material"], o))
        else:
            problems.append(f"{label}: say which material (material: 'PETG Basic black') or spool "
                            "({ams: 1, slot: 3}); template slot numbers mean nothing once the AMS is read")
    if support:
        reqs.append(("support", support, None))
    if support_interface:
        reqs.append(("support interface", support_interface, None))
    for what, req, o in reqs:
        sp = pick(req, what)
        if sp is not None:
            chosen[sp["tray_id"]] = sp
            sp.setdefault("for", []).append(what)
    picked = sorted(chosen.values(), key=lambda t: (t["ams"], t["slot"]))
    if len(picked) > n:
        problems.append(f"the job needs {len(picked)} spools, the template has {n} filament slots")
        picked = picked[:n]
    slot_of = {}
    fmap = [str(x) for x in P._as_list(cfg.get("filament_map") or ["1"] * n)]
    fmap += ["1"] * (n - len(fmap))
    for i, t in enumerate(picked, start=1):
        load_filament_preset(cfg, i, t["preset"], t["color"])
        slot_of[t["tray_id"]] = i
        fmap[i - 1] = str(NOZZLE_NUM.get(t["nozzle"], 1))
    cfg["filament_map"] = fmap[:n]
    cfg["filament_map_mode"] = "Manual"
    for what, req, o in reqs:
        hit = [t for t in picked if what in t.get("for", [])]
        if not hit:
            continue
        s = slot_of[hit[0]["tray_id"]]
        if o is not None:
            o["filament"] = s
        elif what == "support":
            P.set_process(cfg, {"support_filament": s})
        elif what == "support interface":
            P.set_process(cfg, {"support_interface_filament": s})
    report = [{"slot": slot_of[t["tray_id"]], "spool": t["where"], "nozzle": t["nozzle"], "profile": t["preset"],
               "color": t["color"], "remain_pct": t["remain_pct"], "used_for": t.get("for", [])} for t in picked]
    return report, problems
