import asyncio
import csv
import gzip
import hashlib
import io
import json
import os
import tarfile

import aiohttp

BASE_URL = "https://api.softoursistemas.com/infobus"
URL_STOPS = f"{BASE_URL}/old/stops"
URL_ROUTES = f"{BASE_URL}/old/routes"
URL_ROUTE_STOPS = f"{BASE_URL}/routes/{{route_id}}/stops"
URL_ROUTE_SHAPES = f"{BASE_URL}/routes/{{route_id}}/shapes"

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://paternabus.softoursistemas.com",
    "Referer": "https://paternabus.softoursistemas.com/",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "x-db-name": "paternabus",
}

CONCURRENCIA = 10
OUTPUT_ARCHIVE = "data/paternabus/paternabus_data.tar.gz"


def build_csv_bytes(headers, rows):
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(headers)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8")


def build_json_bytes(payload, compact=False):
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    return text.encode("utf-8")


def build_deterministic_targz(files_map):
    """Genera un .tar.gz determinista (mtime=0) para evitar cambios falsos en git/R2."""
    out = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0, compresslevel=9) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            for name in sorted(files_map.keys()):
                raw = files_map[name]
                info = tarfile.TarInfo(name=name)
                info.size = len(raw)
                info.mtime = 0
                info.mode = 0o644
                info.uid = 0
                info.gid = 0
                info.uname = ""
                info.gname = ""
                tar.addfile(info, io.BytesIO(raw))
    return out.getvalue()


def save_bytes_if_changed(path, content):
    new_hash = hashlib.sha256(content).hexdigest()
    if os.path.exists(path):
        with open(path, "rb") as f:
            if hashlib.sha256(f.read()).hexdigest() == new_hash:
                return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(content)
    return True


def sort_key_stop(stop_id):
    return (0, int(stop_id)) if stop_id.isdigit() else (1, stop_id)


def extract_shape_features(geojson, line_code, direction):
    """Devuelve lista de (shape_id, [[lon, lat], ...]) preservando subvariantes."""
    features = geojson.get("features", []) if isinstance(geojson, dict) else []
    extracted = []
    for idx, feat in enumerate(features):
        geom = feat.get("geometry") or {}
        props = feat.get("properties") or {}
        raw_sid = str(props.get("shape_id") or "").strip()
        base_sid = raw_sid or f"{line_code}-d{direction}" + (f"-{idx}" if len(features) > 1 else "")
        gtype = geom.get("type", "")
        raw_coords = geom.get("coordinates") or []

        if gtype == "LineString":
            pts = [[float(p[0]), float(p[1])] for p in raw_coords if isinstance(p, (list, tuple)) and len(p) >= 2]
            if len(pts) >= 2:
                extracted.append((base_sid, pts))
        elif gtype == "MultiLineString":
            for seg_idx, seg in enumerate(raw_coords):
                pts = [[float(p[0]), float(p[1])] for p in seg if isinstance(p, (list, tuple)) and len(p) >= 2]
                if len(pts) >= 2:
                    sid = f"{base_sid}-{seg_idx}" if len(raw_coords) > 1 else base_sid
                    extracted.append((sid, pts))
    return extracted


async def fetch_json(session, sem, url, params=None):
    async with sem:
        for attempt in range(3):
            try:
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=12)) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    if resp.status == 404:
                        return None
                    if resp.status == 429:
                        await asyncio.sleep(1.5 * (attempt + 1))
                        continue
                    resp.raise_for_status()
            except Exception:
                if attempt == 2:
                    raise
                await asyncio.sleep(0.5 * (attempt + 1))
    return None


async def fetch_direction_data(session, sem, route, direction):
    r_id = str(route.get("route_id", "")).strip()
    conc = str(route.get("concesion", "")).strip()
    code = str(route.get("route_short_name", "")).strip()
    params = {"direction": direction}
    if conc:
        params["concesion"] = conc

    stops_data, shapes_data = await asyncio.gather(
        fetch_json(session, sem, URL_ROUTE_STOPS.format(route_id=r_id), params=params),
        fetch_json(session, sem, URL_ROUTE_SHAPES.format(route_id=r_id), params=params),
    )
    features = extract_shape_features(shapes_data, code, direction) if shapes_data else []
    return direction, stops_data, features


async def main():
    sem = asyncio.Semaphore(CONCURRENCIA)
    async with aiohttp.ClientSession(headers=HEADERS) as session:
        print("1. Descargando paradas y líneas de Paternabús...")
        raw_stops, raw_routes = await asyncio.gather(
            fetch_json(session, sem, URL_STOPS),
            fetch_json(session, sem, URL_ROUTES),
        )
        if not isinstance(raw_stops, list) or not isinstance(raw_routes, list):
            raise RuntimeError("Respuesta inesperada al obtener stops/routes de Paternabús")

        # stops.txt (GTFS estándar)
        stops_map = {}
        for s in raw_stops:
            sid = str(s.get("stop_id") or s.get("stop_code") or "").strip()
            if not sid:
                continue
            stops_map[sid] = {
                "stop_id": sid,
                "stop_code": str(s.get("stop_code") or sid).strip(),
                "stop_name": str(s.get("stop_name") or "").strip(),
                "stop_lat": f"{float(s['stop_lat']):.7f}" if s.get("stop_lat") is not None else "",
                "stop_lon": f"{float(s['stop_lon']):.7f}" if s.get("stop_lon") is not None else "",
                "parent_station": str(s.get("parent_station") or "").strip(),
            }

        sorted_stop_ids = sorted(stops_map.keys(), key=sort_key_stop)
        stop_rows = [
            [
                stops_map[sid]["stop_id"],
                stops_map[sid]["stop_code"],
                stops_map[sid]["stop_name"],
                stops_map[sid]["stop_lat"],
                stops_map[sid]["stop_lon"],
                stops_map[sid]["parent_station"],
            ]
            for sid in sorted_stop_ids
        ]
        stops_txt_bytes = build_csv_bytes(
            ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon", "parent_station"],
            stop_rows,
        )

        # lines.json
        routes_sorted = sorted(raw_routes, key=lambda r: str(r.get("route_short_name") or ""))
        lines_list = []
        for r in routes_sorted:
            short_name = str(r.get("route_short_name") or "").strip()
            if not short_name:
                continue
            lines_list.append({
                "line_code": short_name,
                "route_id": str(r.get("route_id") or "").strip(),
                "concesion": str(r.get("concesion") or "").strip(),
                "route_short_name": short_name,
                "route_long_name": str(r.get("route_long_name") or "").strip(),
                "route_color": str(r.get("route_color") or "").strip(),
                "route_text_color": str(r.get("route_text_color") or "").strip(),
            })

        lines_doc = {
            "_descripcion_campos": {
                "line_code": "Código comercial de la línea (ej. 1, 2A, 140B).",
                "route_id": "Identificador interno en Softour (infobus / paternabus).",
                "concesion": "PATERNA (municipal) o PATERNA-ATMV (compartida con Metrobús).",
                "route_short_name": "Nombre corto oficial.",
                "route_long_name": "Descripción oficial de la ruta.",
                "route_color": "Color hexadecimal sin #.",
                "route_text_color": "Color hexadecimal de texto sin #.",
            },
            "total_lines": len(lines_list),
            "lines": lines_list,
        }
        lines_json_bytes = build_json_bytes(lines_doc)

        # routes.json + shapes.txt (preservando cada shape_id por subvariante)
        print(f"2. Descargando recorridos y trazados de {len(routes_sorted)} líneas...")
        routes_out = {}
        shapes_by_id = {}

        for r in routes_sorted:
            code = str(r.get("route_short_name") or "").strip()
            conc = str(r.get("concesion") or "").strip()
            long_name = str(r.get("route_long_name") or "").strip()
            if not code:
                continue

            dir_results = await asyncio.gather(
                fetch_direction_data(session, sem, r, 0),
                fetch_direction_data(session, sem, r, 1),
            )

            variants = []
            for direction, stops_data, features in dir_results:
                shape_ids = []
                for sid, pts in features:
                    if sid not in shapes_by_id:
                        shapes_by_id[sid] = pts
                    if sid not in shape_ids:
                        shape_ids.append(sid)

                raw_dir_stops = stops_data.get("stops", []) if isinstance(stops_data, dict) else []
                ordered_stops = []
                for st in raw_dir_stops:
                    st_id = str(st.get("stop_id") or st.get("stop_code") or "").strip()
                    if not st_id:
                        continue
                    if not ordered_stops or ordered_stops[-1] != st_id:
                        ordered_stops.append(st_id)

                if len(ordered_stops) < 2 and not shape_ids:
                    continue

                first_name = stops_map.get(ordered_stops[0], {}).get("stop_name", "") if ordered_stops else ""
                last_name = stops_map.get(ordered_stops[-1], {}).get("stop_name", "") if ordered_stops else ""
                headsign = last_name or first_name or long_name or code

                variant = {
                    "direction": direction,
                    "headsign": headsign,
                    "route_long_name": long_name,
                    "concesion": conc,
                    "circular": bool(stops_data.get("isCircular")) if isinstance(stops_data, dict) else False,
                    "source": "api",
                    "shape_ids": sorted(shape_ids),
                    "stops": ordered_stops,
                }
                if isinstance(stops_data, dict) and stops_data.get("isSingleDirection") is not None:
                    variant["isSingleDirection"] = bool(stops_data["isSingleDirection"])
                if isinstance(stops_data, dict) and isinstance(stops_data.get("availableDirections"), list):
                    variant["availableDirections"] = stops_data["availableDirections"]

                variants.append(variant)

            if variants:
                routes_out[code] = variants

        shape_rows = []
        for sid in sorted(shapes_by_id.keys()):
            for seq, (lon, lat) in enumerate(shapes_by_id[sid], start=1):
                shape_rows.append([sid, f"{lat:.7f}", f"{lon:.7f}", seq])

        shapes_txt_bytes = build_csv_bytes(
            ["shape_id", "shape_pt_lat", "shape_pt_lon", "shape_pt_sequence"],
            shape_rows,
        )
        routes_json_bytes = build_json_bytes(routes_out, compact=True)

        archive_bytes = build_deterministic_targz({
            "stops.txt": stops_txt_bytes,
            "shapes.txt": shapes_txt_bytes,
            "lines.json": lines_json_bytes,
            "routes.json": routes_json_bytes,
        })

        updated = save_bytes_if_changed(OUTPUT_ARCHIVE, archive_bytes)
        print(
            f"-> {OUTPUT_ARCHIVE}: {'ACTUALIZADO' if updated else 'SIN CAMBIOS (omitido)'} "
            f"({len(archive_bytes)} bytes | {len(sorted_stop_ids)} paradas | "
            f"{len(lines_list)} líneas | {len(shapes_by_id)} shapes)"
        )


if __name__ == "__main__":
    asyncio.run(main())
