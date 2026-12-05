"""
Nabd Urban Physics API (FastAPI 3.0)
— 7 Laws + Terrain Slope + Environmental/Tourism Zoning + Universal Hybrid AI Strategist.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from dataclasses import replace
from backend.api.ai_strategist import PROVIDER_DEFAULTS, run_hybrid_strategist
from backend.engine.dna_synthesizer import synthesize_facility_dna
from backend.engine.catalog import (
    DEMO_AXES,
    DEMO_ZONE_PRESETS,
    SERVICE_CATALOG,
    build_custom_spec,
)
from backend.engine.ingest import DATA_DIR, PRESETS, ingest_area
from backend.engine.physics import (
    DemographicZoneOverride,
    RealityOverrides,
    UrbanGraphEngine,
)
from backend.engine.terrain_env import env_zones_to_geojson

app = FastAPI(title="Nabd Urban Physics Engine", version="3.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

_ENGINE_CACHE: Dict[str, UrbanGraphEngine] = {}
_ENGINE_LOCK = threading.RLock()
_VALID_SLUG_RE = re.compile(r"^[a-zA-Z0-9_-]+$")
_EPHEMERAL_MODE = os.getenv("NABD_EPHEMERAL_DATA", "").strip().lower() in ("1", "true", "yes")
_EPHEMERAL_TMP = tempfile.TemporaryDirectory(prefix="nabd_live_") if _EPHEMERAL_MODE else None


def _active_data_dir() -> Path:
    if _EPHEMERAL_TMP is None:
        return DATA_DIR
    rt = Path(_EPHEMERAL_TMP.name)
    for src in DATA_DIR.glob("*.rl"):
        dst = rt / src.name
        if not dst.exists():
            shutil.copy2(src, dst)
    for src in DATA_DIR.glob("*.build-receipt.json"):
        dst = rt / src.name
        if not dst.exists():
            shutil.copy2(src, dst)
    return rt


def get_engine(slug: str) -> UrbanGraphEngine:
    if not _VALID_SLUG_RE.match(slug):
        raise HTTPException(status_code=400, detail=f"Invalid area slug '{slug}'.")
    with _ENGINE_LOCK:
        active_dir = _active_data_dir()
        db_path = active_dir / f"{slug}.rl"
        if not db_path.exists():
            raise HTTPException(status_code=404, detail=f"Area '{slug}' not found.")
        if slug not in _ENGINE_CACHE:
            _ENGINE_CACHE[slug] = UrbanGraphEngine(db_path)
        return _ENGINE_CACHE[slug]


class DemoZoneInput(BaseModel):
    lat: float
    lon: float
    radius_m: float = 260.0
    preset: Optional[str] = None
    profile: Optional[Dict[str, float]] = None
    strength: float = 0.88


class OverridesInput(BaseModel):
    closed_junctions: List[str] = Field(default_factory=list)
    closed_points: List[Dict[str, float]] = Field(default_factory=list)
    demolished_blocks: List[str] = Field(default_factory=list)
    extra_population: List[Dict[str, Any]] = Field(default_factory=list)
    extra_services: List[Dict[str, Any]] = Field(default_factory=list)
    demographic_zones: List[DemoZoneInput] = Field(default_factory=list)


class CustomDNAInput(BaseModel):
    name: str
    beta_decay: float = 2.0
    alpha_attraction: float = 1.0
    daily_capacity: int = 80
    demand_per_1k_pop: float = 25.0
    ideal_walk_min: float = 10.0
    audience_weights: Dict[str, float] = Field(default_factory=dict)
    competes_with_category: str = "custom"
    time_profile: Optional[Dict[str, float]] = None
    synergy_induces: Optional[Dict[str, float]] = None


class SimulateRequest(BaseModel):
    lat: float
    lon: float
    category: Optional[str] = "barber"
    custom_dna: Optional[CustomDNAInput] = None
    time_of_day: str = "midday"
    attraction_multiplier: float = 1.0
    capacity_multiplier: float = 1.0
    overrides: Optional[OverridesInput] = None
    monte_carlo_runs: int = 200


class OptimizeRequest(BaseModel):
    category: Optional[str] = "barber"
    custom_dna: Optional[CustomDNAInput] = None
    time_of_day: str = "midday"
    top_k: int = 5
    overrides: Optional[OverridesInput] = None


class SynthesizeDnaRequest(BaseModel):
    name: str
    provider: str = "local"
    api_key: str = ""
    model: Optional[str] = None
    custom_base_url: Optional[str] = None


class IllusionRequest(BaseModel):
    category: str = "pharmacy"
    circuity_threshold: float = 1.6
    overrides: Optional[OverridesInput] = None


class SyncAreaRequest(BaseModel):
    lat: float
    lon: float
    radius_m: float = 750.0
    label: Optional[str] = None
    slug: Optional[str] = None
    force: bool = False


class ChatRequest(BaseModel):
    message: str
    lat: float
    lon: float
    category: str = "barber"
    time_of_day: str = "midday"
    overrides: Optional[OverridesInput] = None
    provider: str = "local"
    api_key: str = ""
    model: Optional[str] = None
    custom_base_url: Optional[str] = None
    history: List[Dict[str, str]] = Field(default_factory=list)
    lang: str = "en"


def _to_overrides(ov: Optional[OverridesInput]) -> Optional[RealityOverrides]:
    if ov is None:
        return None
    return RealityOverrides(
        closed_junctions=ov.closed_junctions,
        closed_points=ov.closed_points,
        demolished_blocks=ov.demolished_blocks,
        extra_population=ov.extra_population,
        extra_services=ov.extra_services,
        demographic_zones=[
            DemographicZoneOverride(
                lat=z.lat, lon=z.lon, radius_m=z.radius_m,
                preset=z.preset, profile=z.profile, strength=z.strength,
            )
            for z in ov.demographic_zones
        ],
    )


def _extract_raw_building_polygons(slug: str) -> Dict[str, List[List[float]]]:
    raw_path = DATA_DIR / "raw" / f"{slug}.osm.json"
    if not raw_path.exists():
        return {}
    raw = json.loads(raw_path.read_text(encoding="utf-8"))
    nodes: Dict[int, List[float]] = {}
    polys: Dict[str, List[List[float]]] = {}
    for el in raw.get("elements", []):
        if el["type"] == "node":
            nodes[el["id"]] = [el["lon"], el["lat"]]
    for el in raw.get("elements", []):
        if el["type"] == "way" and "building" in el.get("tags", {}):
            coords = [nodes[nid] for nid in el.get("nodes", []) if nid in nodes]
            if len(coords) >= 3:
                if coords[0] != coords[-1]:
                    coords.append(coords[0])
                polys[f"blk_{el['id']}"] = coords
    return polys




def _build_custom_from_input(d: Optional[CustomDNAInput]):
    if d is None:
        return None
    spec = build_custom_spec(
        name=d.name,
        beta_decay=d.beta_decay,
        alpha_attraction=d.alpha_attraction,
        daily_capacity=d.daily_capacity,
        demand_per_1k_pop=d.demand_per_1k_pop,
        ideal_walk_min=d.ideal_walk_min,
        audience_weights=d.audience_weights,
        competes_with_category=d.competes_with_category,
    )
    updates: Dict[str, Any] = {}
    if d.competes_with_category in SERVICE_CATALOG:
        updates["key"] = d.competes_with_category
    if d.time_profile:
        updates["time_profile"] = d.time_profile
    if d.synergy_induces:
        updates["synergy_induces"] = d.synergy_induces
    return replace(spec, **updates) if updates else spec


@app.get("/api/health")
def health() -> Dict[str, str]:
    return {"status": "ok", "engine": "Nabd Urban Physics 3.0"}


@app.get("/api/catalog")
def get_catalog() -> Dict[str, Any]:
    available_dbs = sorted([p.stem for p in DATA_DIR.glob("*.rl")])
    services = {
        k: {
            "key": v.key, "label_en": v.label_en, "label_ar": v.label_ar,
            "beta_decay": v.beta_decay, "alpha_attraction": v.alpha_attraction,
            "ideal_walk_min": v.ideal_walk_min, "daily_capacity": v.daily_capacity,
            "audience_weights": v.audience_weights, "synergy_induces": v.synergy_induces,
        }
        for k, v in SERVICE_CATALOG.items()
    }
    return {
        "available_areas": available_dbs,
        "presets": PRESETS,
        "services": services,
        "demo_axes": list(DEMO_AXES),
        "demo_zone_presets": DEMO_ZONE_PRESETS,
        "ai_providers": list(PROVIDER_DEFAULTS.keys()),
    }


@app.get("/api/area/{slug}/layers")
def get_area_layers(slug: str) -> Dict[str, Any]:
    eng = get_engine(slug)
    raw_polys = _extract_raw_building_polygons(slug)

    decision_by_parcel: Dict[str, str] = {}
    for dec in eng.list_agent_decisions(limit=200):
        pid = dec.get("parcel_id")
        if pid and pid not in decision_by_parcel:
            decision_by_parcel[pid] = str(dec.get("status") or "")

    b_features = []
    for i, b in enumerate(eng.blocks):
        demo_vec = eng._base_block_demo[i]
        dom_axis = DEMO_AXES[int(demo_vec.argmax())]
        ring = raw_polys.get(b["id"])
        if not ring:
            d = 0.00011
            lat, lon = b["lat"], b["lon"]
            ring = [
                [lon - d, lat - d], [lon + d, lat - d],
                [lon + d, lat + d], [lon - d, lat + d], [lon - d, lat - d],
            ]
        day_p = int(b.get("day_pop") if b.get("day_pop") is not None else b["est_pop"])
        night_p = int(b.get("night_pop") if b.get("night_pop") is not None else b["est_pop"])
        day_ratio = round(day_p / max(day_p + night_p, 1), 3)
        b_features.append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {
                "id": b["id"],
                "est_pop": b["est_pop"],
                "day_pop": day_p,
                "night_pop": night_p,
                "day_ratio": day_ratio,
                "levels": b["levels"],
                "gfa_m2": b.get("gfa_m2", round(float(b.get("area_m2", 120.0)) * int(b.get("levels", 1)), 1)),
                "land_use": b.get("land_use", "residential"),
                "site_suitability": b.get("site_suitability", "residential_only"),
                "ownership_status": b.get("ownership_status", "private_residential"),
                "decision_status": decision_by_parcel.get(b["id"], ""),
                "height": round(float(b["levels"]) * 3.8, 1),
                "dominant_demo": dom_axis,
                "students_pct": round(float(demo_vec[0]) * 100.0, 1),
                "families_pct": round(float(demo_vec[3]) * 100.0, 1),
            },
        })

    seen_edges: set[tuple[str, str]] = set()
    s_features = []
    for e in eng.streets:
        pair = (e["src"], e["dst"]) if e["src"] < e["dst"] else (e["dst"], e["src"])
        if pair in seen_edges:
            continue
        seen_edges.add(pair)
        u_idx = eng.j_index[e["src"]]
        v_idx = eng.j_index[e["dst"]]
        u, v = eng.junctions[u_idx], eng.junctions[v_idx]
        slope_pct = round(abs(float(eng.j_elev[v_idx] - eng.j_elev[u_idx])) / max(float(e["length_m"]), 1.0) * 100.0, 1) if eng.has_elevation else 0.0
        s_features.append({
            "type": "Feature",
            "geometry": {"type": "LineString", "coordinates": [[u["lon"], u["lat"]], [v["lon"], v["lat"]]]},
            "properties": {
                "src": e["src"], "dst": e["dst"], "highway": e["highway"],
                "length_m": e["length_m"], "walk_min": e["walk_min"],
                "capacity": e["capacity"], "slope_pct": slope_pct,
            },
        })

    srv_features = []
    for s in eng.services:
        spec = SERVICE_CATALOG.get(s["category"])
        srv_features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [s["lon"], s["lat"]]},
            "properties": {
                "id": s["id"], "name": s["name"], "category": s["category"],
                "label_ar": spec.label_ar if spec else s["category"],
                "attraction": s["attraction"], "capacity": s["capacity"],
            },
        })

    elev_min = round(float(eng.j_elev.min()), 1) if eng.has_elevation else None
    elev_max = round(float(eng.j_elev.max()), 1) if eng.has_elevation else None

    return {
        "meta": eng.meta,
        "stats": {
            "junctions": len(eng.junctions),
            "streets": len(s_features),
            "blocks": len(eng.blocks),
            "services": len(eng.services),
            "env_zones": len(eng.env_zones),
            "elev_min_m": elev_min,
            "elev_max_m": elev_max,
            "total_est_pop": sum(int(b["est_pop"]) for b in eng.blocks),
        },
        "buildings": {"type": "FeatureCollection", "features": b_features},
        "streets": {"type": "FeatureCollection", "features": s_features},
        "services": {"type": "FeatureCollection", "features": srv_features},
        "env_zones": env_zones_to_geojson(eng.env_zones),
    }


@app.post("/api/area/sync")
def sync_live_area(req: SyncAreaRequest) -> Dict[str, Any]:
    slug = req.slug or f"live_{req.lat:.3f}_{req.lon:.3f}".replace(".", "_").replace("-", "m")
    if not _VALID_SLUG_RE.match(slug):
        raise HTTPException(status_code=400, detail=f"Invalid area slug '{slug}'.")
    label = req.label or f"Live ({req.lat:.4f}, {req.lon:.4f})"
    try:
        meta = ingest_area(slug, label, req.lat, req.lon, req.radius_m, force=req.force)
        with _ENGINE_LOCK:
            old_eng = _ENGINE_CACHE.pop(slug, None)
            if old_eng is not None:
                old_eng.close()
        get_engine(slug)
        return {"status": "synced", "slug": slug, "meta": meta}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/area/{slug}/simulate")
def simulate(slug: str, req: SimulateRequest) -> Dict[str, Any]:
    eng = get_engine(slug)
    ov = _to_overrides(req.overrides)
    custom_spec = _build_custom_from_input(req.custom_dna)
    try:
        return eng.simulate_injection(
            lat=req.lat, lon=req.lon, category=req.category, custom_spec=custom_spec,
            time_of_day=req.time_of_day, attraction_multiplier=req.attraction_multiplier,
            capacity_multiplier=req.capacity_multiplier, overrides=ov,
            monte_carlo_runs=req.monte_carlo_runs,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/area/{slug}/illusions")
def illusions(slug: str, req: IllusionRequest) -> Dict[str, Any]:
    eng = get_engine(slug)
    return eng.detect_topological_illusions(
        category=req.category, overrides=_to_overrides(req.overrides),
        circuity_threshold=req.circuity_threshold,
    )


@app.post("/api/area/{slug}/optimize")
def optimize(slug: str, req: OptimizeRequest) -> Dict[str, Any]:
    eng = get_engine(slug)
    custom_spec = _build_custom_from_input(req.custom_dna)
    top = eng.optimize_locations(
        category=req.category, custom_spec=custom_spec, time_of_day=req.time_of_day,
        top_k=req.top_k, overrides=_to_overrides(req.overrides),
    )
    return {"category": req.custom_dna.name if req.custom_dna else req.category, "time_of_day": req.time_of_day, "top_locations": top}


@app.post("/api/dna/synthesize")
def synthesize_dna_endpoint(req: SynthesizeDnaRequest) -> Dict[str, Any]:
    return synthesize_facility_dna(
        name=req.name,
        provider=req.provider,
        api_key=req.api_key,
        model=req.model,
        custom_base_url=req.custom_base_url,
    )


@app.post("/api/area/{slug}/chat")
def strategist_chat(slug: str, req: ChatRequest) -> Dict[str, Any]:
    eng = get_engine(slug)
    return run_hybrid_strategist(
        eng=eng,
        message=req.message,
        lat=req.lat,
        lon=req.lon,
        active_category=req.category,
        time_of_day=req.time_of_day,
        overrides=_to_overrides(req.overrides),
        provider=req.provider,
        api_key=req.api_key,
        model=req.model,
        custom_base_url=req.custom_base_url,
        history=req.history,
        lang=req.lang,
    )


@app.get("/api/geocode")
def geocode_place(q: str, lang: str = "en") -> Dict[str, Any]:
    """Global city/neighborhood search via OpenStreetMap Nominatim."""
    query = q.strip()
    if len(query) < 2:
        return {"results": []}
    params = urllib.parse.urlencode({"q": query, "format": "json", "limit": 5})
    url = f"https://nominatim.openstreetmap.org/search?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "NabdUrbanPhysics/3.0 (global-search)",
            "Accept-Language": "ar,en" if lang == "ar" else "en,ar",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        results = [
            {
                "display_name": item.get("display_name", ""),
                "lat": float(item["lat"]),
                "lon": float(item["lon"]),
                "type": item.get("type", ""),
            }
            for item in raw
        ]
        return {"results": results}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Geocode lookup failed: {exc}")


# =============================================================================
# Nabd v2 — Live Relate Telemetry, Read-Only Cypher & Persistent Agent Memory
# =============================================================================
import atexit as _atexit
import re as _re

_API_FORBIDDEN_CYPHER = _re.compile(
    r"\b(CREATE|DELETE|DETACH|SET|MERGE|REMOVE|DROP|CALL|LOAD|FOREACH)\b",
    _re.IGNORECASE,
)
_VALID_DECISION_STATUSES = {"APPROVED", "REJECTED", "WATCHLIST"}


def _shutdown_cached_engines() -> None:
    with _ENGINE_LOCK:
        for _eng in list(_ENGINE_CACHE.values()):
            try:
                _eng.close()
            except Exception:
                pass
        _ENGINE_CACHE.clear()


_atexit.register(_shutdown_cached_engines)


class RelateCypherRequest(BaseModel):
    cypher: str = Field(..., min_length=6, max_length=4000)
    limit: int = Field(default=50, ge=1, le=200)


class AgentDecisionRequest(BaseModel):
    parcel_id: str = Field(..., min_length=1)
    category: str = Field(default="clinic", min_length=1)
    status: str = Field(..., description="APPROVED | REJECTED | WATCHLIST")
    reason: str = Field(..., min_length=2, max_length=1000)
    actor: str = Field(default="studio", max_length=80)
    metrics: Dict[str, Any] = Field(default_factory=dict)
    block_ownership: bool = Field(default=False)


class ParcelOwnershipRequest(BaseModel):
    ownership_status: str = Field(..., min_length=2, max_length=80)
    note: str = Field(default="", max_length=500)


@app.get("/api/area/{slug}/relate/info")
def get_relate_info(slug: str) -> Dict[str, Any]:
    eng = get_engine(slug)
    info = eng.relate.store_info()
    receipt_path = _active_data_dir() / f"{slug}.build-receipt.json"
    receipt = None
    if receipt_path.exists():
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except Exception:
            receipt = None
    return {
        "slug": slug,
        "schema_version": eng.meta.get("schema_version", "2.0"),
        "store_info": info,
        "build_receipt": receipt,
        "trace_count": len(eng.relate.recent_traces(limit=100)),
    }


@app.get("/api/area/{slug}/relate/traces")
def get_relate_traces(slug: str, limit: int = 30) -> Dict[str, Any]:
    eng = get_engine(slug)
    lim = max(1, min(int(limit), 100))
    traces = eng.relate.recent_traces(limit=lim)
    return {
        "slug": slug,
        "count": len(traces),
        "traces": traces,
    }


@app.post("/api/area/{slug}/relate/cypher")
def run_relate_cypher_api(slug: str, req: RelateCypherRequest) -> Dict[str, Any]:
    if _API_FORBIDDEN_CYPHER.search(req.cypher):
        raise HTTPException(
            status_code=400,
            detail="Write or procedure clauses are blocked. Only read-only MATCH/RETURN queries are permitted.",
        )
    eng = get_engine(slug)
    try:
        res = eng.relate.query(req.cypher, tag="api:cypher_readonly")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Cypher execution failed: {exc}") from exc
    return {
        "slug": slug,
        "row_count": len(res.rows),
        "elapsed_ms": round(float(res.timings.get("elapsed_ms", 0.0)), 3),
        "rows": res.rows[: req.limit],
    }


@app.get("/api/area/{slug}/decisions")
def get_agent_decisions(slug: str, limit: int = 50) -> Dict[str, Any]:
    eng = get_engine(slug)
    lim = max(1, min(int(limit), 200))
    decisions = eng.list_agent_decisions(limit=lim)
    return {
        "slug": slug,
        "count": len(decisions),
        "decisions": decisions,
    }


@app.post("/api/area/{slug}/decisions")
def create_agent_decision(slug: str, req: AgentDecisionRequest) -> Dict[str, Any]:
    status_norm = req.status.strip().upper()
    if status_norm not in _VALID_DECISION_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status '{req.status}'. Must be one of {sorted(_VALID_DECISION_STATUSES)}.",
        )
    eng = get_engine(slug)
    if req.parcel_id not in eng.p_index:
        raise HTTPException(status_code=404, detail=f"Parcel '{req.parcel_id}' not found in '{slug}'.")
    decision = eng.commit_agent_decision(
        parcel_id=req.parcel_id,
        category=req.category,
        status=status_norm,
        reason=req.reason,
        actor=req.actor,
        metrics=req.metrics,
    )
    ownership_update = None
    if req.block_ownership:
        ownership_update = eng.set_parcel_ownership(
            parcel_id=req.parcel_id,
            ownership_status="BLOCKED_OWNERSHIP",
            note=req.reason,
        )
    return {
        "slug": slug,
        "tx_state": "COMMITTED",
        "decision": decision,
        "ownership_update": ownership_update,
    }


@app.post("/api/area/{slug}/parcels/{parcel_id}/ownership")
def update_parcel_ownership(slug: str, parcel_id: str, req: ParcelOwnershipRequest) -> Dict[str, Any]:
    eng = get_engine(slug)
    if parcel_id not in eng.p_index:
        raise HTTPException(status_code=404, detail=f"Parcel '{parcel_id}' not found in '{slug}'.")
    updated = eng.set_parcel_ownership(
        parcel_id=parcel_id,
        ownership_status=req.ownership_status.strip(),
        note=req.note,
    )
    return {
        "slug": slug,
        "tx_state": "COMMITTED",
        "parcel": updated,
    }


@app.post("/api/demo/reset")
def reset_demo_state() -> Dict[str, Any]:
    """Reset ephemeral public demo bundles back to clean SHA-256 verified baselines."""
    with _ENGINE_LOCK:
        _shutdown_cached_engines()
        if _EPHEMERAL_TMP is not None:
            rt = Path(_EPHEMERAL_TMP.name)
            for item in rt.iterdir():
                if item.is_file():
                    item.unlink()
            _active_data_dir()
        available = sorted(p.stem for p in _active_data_dir().glob("*.rl"))
    return {
        "status": "reset",
        "ephemeral_mode": _EPHEMERAL_MODE,
        "available_areas": available,
    }


_FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if (_FRONTEND_DIST / "index.html").exists():
    _ASSETS_DIR = _FRONTEND_DIST / "assets"
    if _ASSETS_DIR.exists():
        app.mount("/assets", StaticFiles(directory=str(_ASSETS_DIR)), name="frontend-assets")

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found.")
        candidate = (_FRONTEND_DIST / full_path).resolve()
        if full_path and candidate.is_file() and _FRONTEND_DIST.resolve() in candidate.parents:
            return FileResponse(str(candidate))
        return FileResponse(str(_FRONTEND_DIST / "index.html"))
