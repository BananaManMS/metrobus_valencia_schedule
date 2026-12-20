import asyncio
import aiohttp
import json
import os
import hashlib
import math

URL_STOPS_BASE = "https://api.softoursistemas.com/metrobus/old/stops"
URL_STOP_ROUTES = "https://api.softoursistemas.com/metrobus/stops/code/{stop_code}/routes"
URL_ROUTE_SHAPES = "https://api.softoursistemas.com/metrobus/routes/{route_id}/shapes"
URL_ROUTE_STOPS = "https://api.softoursistemas.com/metrobus/routes/{route_id}/stops"

CONCURRENCIA = 15

# Parámetros geométricos para proyectar paradas sobre las polilíneas cuando la API no devuelve orden directo
METERS_PER_DEG_LAT = 111320.0
MAX_SNAP_DIST_M = 130.0
FALLBACK_SNAP_DIST_M = 260.0
OPPOSITE_DIR_MARGIN_M = 15.0
SIBLING_STOP_DIST_M = 90.0
SIBLING_ALONG_DIFF_M = 160.0


def encode_polyline(coordinates):
    """
    Convierte una lista GeoJSON [[lon, lat], ...] al formato estándar Encoded Polyline.
    """
    if not coordinates:
        return ""
    result = []
    prev_lat, prev_lon = 0, 0
    for pt in coordinates:
        lon, lat = pt[0], pt[1]
        lat_int = round(lat * 1e5)
        lon_int = round(lon * 1e5)
        d_lat = lat_int - prev_lat
        d_lon = lon_int - prev_lon
        prev_lat, prev_lon = lat_int, lon_int
        for delta in (d_lat, d_lon):
            delta = ~(delta << 1) if delta < 0 else (delta << 1)
            while delta >= 0x20:
                result.append(chr((0x20 | (delta & 0x1f)) + 63))
                delta >>= 5
            result.append(chr(delta + 63))
    return "".join(result)


def guardar_json_si_cambia(ruta_archivo, nuevo_contenido, compact=False):
    """
    Compara el hash SHA-256 del contenido generado con el existente en disco.
    Solo escribe en el sistema de archivos si hay cambios reales en los datos.
    Devuelve True si se actualizó, False si era idéntico.
    """
    if compact:
        nuevo_texto = json.dumps(
            nuevo_contenido,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
    else:
        nuevo_texto = json.dumps(
            nuevo_contenido,
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )

    nuevo_bytes = nuevo_texto.encode("utf-8")
    nuevo_hash = hashlib.sha256(nuevo_bytes).hexdigest()

    if os.path.exists(ruta_archivo):
        with open(ruta_archivo, "rb") as f:
            existente_hash = hashlib.sha256(f.read()).hexdigest()
        if nuevo_hash == existente_hash:
            return False

    os.makedirs(os.path.dirname(ruta_archivo), exist_ok=True)
    with open(ruta_archivo, "wb") as f:
        f.write(nuevo_bytes)
    return True


def extract_coords_from_geojson(data):
    """
    Extrae una lista plana de puntos [[lon, lat], ...] desde un FeatureCollection
    soportando tanto LineString como MultiLineString.
    """
    features = data.get("features", []) if isinstance(data, dict) else []
    if not features:
        return []

    flat_coords = []
    for feat in features:
        geom = feat.get("geometry") or {}
        gtype = geom.get("type", "")
        raw = geom.get("coordinates") or []
        if gtype == "LineString":
            for pt in raw:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    flat_coords.append([float(pt[0]), float(pt[1])])
        elif gtype == "MultiLineString":
            for segment in raw:
                if isinstance(segment, (list, tuple)):
                    for pt in segment:
                        if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                            flat_coords.append([float(pt[0]), float(pt[1])])
        elif isinstance(raw, list) and raw and isinstance(raw[0], (list, tuple)):
            if len(raw[0]) >= 2 and isinstance(raw[0][0], (int, float)):
                for pt in raw:
                    if len(pt) >= 2:
                        flat_coords.append([float(pt[0]), float(pt[1])])
    return flat_coords


# -------------------------------------------------------------------------
# FASE 1: Obtener paradas y censo de líneas
# -------------------------------------------------------------------------
async def fetch_stop_and_lines(session, sem, raw_stop):
    stop_id = str(
        raw_stop.get("stop_id")
        or raw_stop.get("stop_code")
        or raw_stop.get("_id")
        or ""
    ).strip()
    url = URL_STOP_ROUTES.format(stop_code=stop_id)

    line_codes = []
    lines_metadata = []

    async with sem:
        for intento in range(3):
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        if isinstance(data, list):
                            for r in data:
                                short_name = r.get("route_short_name")
                                if short_name:
                                    s_name = str(short_name).strip()
                                    line_codes.append(s_name)
                                    lines_metadata.append({
                                        "line_code": s_name,
                                        "route_id": str(r.get("route_id", "")).strip(),
                                        "concesion": str(r.get("concesion", "")).strip(),
                                        "route_short_name": s_name,
                                        "route_long_name": str(r.get("route_long_name", "")).strip(),
                                    })
                        break
                    elif resp.status == 429:
                        await asyncio.sleep(1.5 * (intento + 1))
            except Exception:
                await asyncio.sleep(0.5)

    stop_clean = {
        "stop_id": stop_id,
        "stop_name": str(raw_stop.get("stop_name", "")).strip(),
        "stop_lat": float(raw_stop.get("stop_lat")) if raw_stop.get("stop_lat") is not None else None,
        "stop_lon": float(raw_stop.get("stop_lon")) if raw_stop.get("stop_lon") is not None else None,
        "lines": sorted(list(set(line_codes))),
    }

    parent = raw_stop.get("parent_station")
    if parent and str(parent).strip():
        stop_clean["parent_station"] = str(parent).strip()

    return stop_clean, lines_metadata


# -------------------------------------------------------------------------
# FASE 2: Descargar polilínea y (si existe) paradas ordenadas por dirección
# -------------------------------------------------------------------------
async def fetch_shape_direction(session, sem, route_id, concesion, direction):
    url = URL_ROUTE_SHAPES.format(route_id=route_id)
    params = {"direction": direction, "concesion": concesion}

    async with sem:
        for intento in range(3):
            try:
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        coords = extract_coords_from_geojson(data)
                        if coords:
                            return direction, coords, encode_polyline(coords)
                        return direction, [], ""
                    elif resp.status == 429:
                        await asyncio.sleep(1.5 * (intento + 1))
                    elif resp.status == 404:
                        break
            except Exception:
                await asyncio.sleep(0.5)
    return direction, [], ""


async def fetch_route_stops_api(session, sem, route_id, concesion, direction, valid_stop_ids):
    """
    Intenta consultar el endpoint de paradas ordenadas por ruta y sentido.
    Devuelve (lista_stop_ids, headsign_opcional) o ([], "") si no está disponible.
    """
    url = URL_ROUTE_STOPS.format(route_id=route_id)
    params = {"direction": direction, "concesion": concesion}

    async with sem:
        for intento in range(2):
            try:
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status == 404:
                        return [], ""
                    if resp.status == 429:
                        await asyncio.sleep(1.5 * (intento + 1))
                        continue
                    if resp.status != 200:
                        return [], ""

                    data = await resp.json()
                    raw_items = []
                    headsign = ""

                    if isinstance(data, list):
                        raw_items = data
                    elif isinstance(data, dict):
                        headsign = str(
                            data.get("headsign")
                            or data.get("direction_name")
                            or data.get("trip_headsign")
                            or ""
                        ).strip()
                        if isinstance(data.get("stops"), list):
                            raw_items = data["stops"]
                        elif isinstance(data.get("features"), list):
                            raw_items = [
                                (f.get("properties") or f) for f in data["features"] if isinstance(f, dict)
                            ]
                        elif isinstance(data.get("data"), list):
                            raw_items = data["data"]

                    if not raw_items:
                        return [], headsign

                    # Ordenar por stop_sequence / order si viene informado
                    indexed = []
                    for idx, item in enumerate(raw_items):
                        if not isinstance(item, dict):
                            sid = str(item).strip()
                            if sid:
                                indexed.append((idx, sid))
                            continue
                        sid = str(
                            item.get("stop_id")
                            or item.get("stop_code")
                            or item.get("codigo")
                            or item.get("id")
                            or ""
                        ).strip()
                        if not sid:
                            continue
                        seq = item.get("stop_sequence")
                        if seq is None:
                            seq = item.get("sequence")
                        if seq is None:
                            seq = item.get("order")
                        try:
                            seq_val = int(seq) if seq is not None else idx
                        except (ValueError, TypeError):
                            seq_val = idx
                        indexed.append((seq_val, sid))

                    indexed.sort(key=lambda x: x[0])

                    ordered_ids = []
                    for _, sid in indexed:
                        if valid_stop_ids and sid not in valid_stop_ids:
                            continue
                        if not ordered_ids or ordered_ids[-1] != sid:
                            ordered_ids.append(sid)

                    return ordered_ids, headsign
            except Exception:
                await asyncio.sleep(0.4)

    return [], ""


# -------------------------------------------------------------------------
# FASE 3: Proyección geométrica determinista de paradas sobre la polilínea
# -------------------------------------------------------------------------
def prepare_polyline_xy(coords):
    """
    Convierte [[lon, lat], ...] a coordenadas métricas locales (x, y) y longitudes acumuladas.
    """
    if len(coords) < 2:
        return None

    ref_lat = sum(pt[1] for pt in coords) / len(coords)
    cos_lat = math.cos(math.radians(ref_lat))
    scale_x = METERS_PER_DEG_LAT * cos_lat

    pts = [(pt[0] * scale_x, pt[1] * METERS_PER_DEG_LAT) for pt in coords]
    cum = [0.0]
    for i in range(len(pts) - 1):
        seg_len = math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
        cum.append(cum[-1] + seg_len)

    return {
        "pts": pts,
        "cum": cum,
        "total_len": cum[-1],
        "scale_x": scale_x,
    }


def project_stop_onto_polyline(stop, poly):
    """
    Proyecta una parada sobre la polilínea métrica.
    Devuelve (dist_m, along_m, signed_right_m).
    En circulación por la derecha (España), signed_right_m > 0 indica el lado derecho del sentido de marcha.
    """
    px = stop["stop_lon"] * poly["scale_x"]
    py = stop["stop_lat"] * METERS_PER_DEG_LAT
    pts = poly["pts"]
    cum = poly["cum"]

    best_dist = float("inf")
    best_along = 0.0
    best_signed_right = 0.0

    for i in range(len(pts) - 1):
        ax, ay = pts[i]
        bx, by = pts[i + 1]
        dx = bx - ax
        dy = by - ay
        seg_len_sq = dx * dx + dy * dy

        if seg_len_sq <= 1e-9:
            t = 0.0
            cx, cy = ax, ay
            seg_len = 0.0
        else:
            t = ((px - ax) * dx + (py - ay) * dy) / seg_len_sq
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0
            cx = ax + t * dx
            cy = ay + t * dy
            seg_len = math.sqrt(seg_len_sq)

        dist = math.hypot(px - cx, py - cy)
        if dist < best_dist:
            best_dist = dist
            best_along = cum[i] + t * seg_len
            if seg_len > 1e-6:
                # Normal hacia la derecha del vector (dx, dy) es (dy, -dx)
                best_signed_right = ((px - cx) * dy + (py - cy) * (-dx)) / seg_len
            else:
                best_signed_right = 0.0

    return best_dist, best_along, best_signed_right


def haversine_m(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def is_shape_circular(coords, total_len):
    if len(coords) < 4 or total_len < 1500.0:
        return False
    start_lon, start_lat = coords[0]
    end_lon, end_lat = coords[-1]
    return haversine_m(start_lat, start_lon, end_lat, end_lon) <= 350.0


def build_ordered_stops_from_shapes(candidate_stops, dir_coords_map):
    """
    Ordena las paradas candidatas de una línea para cada dirección (0 y 1) usando
    la geometría oficial de sus polilíneas.
    """
    valid_stops = [
        s for s in candidate_stops
        if s.get("stop_lat") is not None and s.get("stop_lon") is not None
    ]
    if not valid_stops:
        return {}

    polys = {}
    for d, coords in dir_coords_map.items():
        poly = prepare_polyline_xy(coords)
        if poly and poly["total_len"] > 20.0:
            polys[d] = poly

    if not polys:
        return {}

    # Proyectar cada parada sobre todas las direcciones disponibles
    projections = {d: {} for d in polys}
    for d, poly in polys.items():
        for s in valid_stops:
            projections[d][s["stop_id"]] = project_stop_onto_polyline(s, poly)

    result_by_dir = {}

    for d in sorted(polys.keys()):
        other_dirs = [od for od in polys.keys() if od != d]

        def collect_matches(max_dist):
            matched = []
            for s in valid_stops:
                sid = s["stop_id"]
                dist_d, along_d, right_d = projections[d][sid]
                if dist_d > max_dist:
                    continue

                # Si la parada está claramente en la calzada/tramo exclusivo del sentido opuesto, omitirla
                exclusive_other = False
                for od in other_dirs:
                    dist_o, _, _ = projections[od][sid]
                    if dist_o + OPPOSITE_DIR_MARGIN_M < dist_d:
                        exclusive_other = True
                        break
                if exclusive_other:
                    continue

                matched.append({
                    "stop": s,
                    "stop_id": sid,
                    "dist": dist_d,
                    "along": along_d,
                    "right": right_d,
                })
            return matched

        matched = collect_matches(MAX_SNAP_DIST_M)
        if len(matched) < 2:
            matched = collect_matches(FALLBACK_SNAP_DIST_M)

        if len(matched) < 2:
            continue

        # Resolver pares de paradas enfrentadas (mismo parent_station o muy próximas a la misma altura)
        # priorizando la acera derecha del sentido de marcha (right >= -4m) y menor distancia.
        matched.sort(key=lambda x: x["along"])

        def quality_score(item):
            # Penalizar acera izquierda cuando hay una parada hermana en la acera derecha
            left_penalty = 35.0 if item["right"] < -5.0 else 0.0
            return item["dist"] + left_penalty

        filtered = []
        for item in matched:
            if not filtered:
                filtered.append(item)
                continue

            prev = filtered[-1]
            same_parent = (
                item["stop"].get("parent_station")
                and item["stop"].get("parent_station") == prev["stop"].get("parent_station")
            )
            geo_dist = haversine_m(
                prev["stop"]["stop_lat"],
                prev["stop"]["stop_lon"],
                item["stop"]["stop_lat"],
                item["stop"]["stop_lon"],
            )
            close_along = abs(item["along"] - prev["along"]) <= SIBLING_ALONG_DIFF_M
            opposite_sides = (prev["right"] * item["right"]) < -12.0

            if (same_parent and close_along) or (geo_dist <= SIBLING_STOP_DIST_M and close_along and opposite_sides):
                if quality_score(item) < quality_score(prev):
                    filtered[-1] = item
            else:
                filtered.append(item)

        ordered_ids = []
        for item in filtered:
            sid = item["stop_id"]
            if not ordered_ids or ordered_ids[-1] != sid:
                ordered_ids.append(sid)

        if len(ordered_ids) >= 2:
            result_by_dir[d] = ordered_ids

    return result_by_dir


# -------------------------------------------------------------------------
# Orquestador Principal
# -------------------------------------------------------------------------
async def main():
    sem = asyncio.Semaphore(CONCURRENCIA)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    os.makedirs("data", exist_ok=True)

    async with aiohttp.ClientSession(headers=headers) as session:
        # 1. Descargar catálogo base de paradas
        print("1. Descargando paradas base...")
        async with session.get(URL_STOPS_BASE, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            raw_stops = await resp.json()

        # 2. Consultar líneas activas para cada parada
        print(f"2. Escaneando {len(raw_stops)} paradas...")
        stop_tasks = [fetch_stop_and_lines(session, sem, s) for s in raw_stops]
        stops_results = await asyncio.gather(*stop_tasks)

        paradas_finales = []
        catalogo_lineas = {}
        stops_by_id = {}
        stops_by_line = {}

        for p_clean, metadatos in stops_results:
            paradas_finales.append(p_clean)
            sid = p_clean["stop_id"]
            if sid:
                stops_by_id[sid] = p_clean
            for lc in p_clean["lines"]:
                stops_by_line.setdefault(lc, []).append(p_clean)
            for m in metadatos:
                code = m["line_code"]
                if code not in catalogo_lineas:
                    catalogo_lineas[code] = m

        valid_stop_ids = set(stops_by_id.keys())

        # Orden determinista para paradas
        paradas_finales.sort(key=lambda x: int(x["stop_id"]) if x["stop_id"].isdigit() else x["stop_id"])

        # -----------------------------------------------------------------
        # ARCHIVO 1: data/metrobus_stops.json
        # -----------------------------------------------------------------
        doc_stops = {
            "_descripcion_campos": {
                "stop_id": "Identificador numérico único de la parada en Metrobús.",
                "stop_name": "Nombre oficial de la parada.",
                "stop_lat": "Latitud WGS84.",
                "stop_lon": "Longitud WGS84.",
                "lines": "Códigos de líneas comerciales que operan en la parada.",
                "parent_station": "(Opcional) Identificador del nodo/estación nodriza padre.",
            },
            "stops": paradas_finales,
        }
        stops_actualizado = guardar_json_si_cambia("data/metrobus_stops.json", doc_stops)
        print(f"-> data/metrobus_stops.json: {'ACTUALIZADO' if stops_actualizado else 'SIN CAMBIOS (omitido)'}")

        # -----------------------------------------------------------------
        # ARCHIVO 2: data/metrobus_lines.json
        # -----------------------------------------------------------------
        lineas_ordenadas = [catalogo_lineas[k] for k in sorted(catalogo_lineas.keys())]
        doc_lines = {
            "_descripcion_campos": {
                "line_code": "Código comercial de la línea para matching en la app (ej. 170B).",
                "route_id": "Identificador interno de la ruta en la API de Softour.",
                "concesion": "Código oficial de la concesión administrativa (ej. CV102, CV106).",
                "route_short_name": "Nombre corto oficial de la ruta.",
                "route_long_name": "Descripción completa de la ruta e itinerario.",
            },
            "total_lines": len(lineas_ordenadas),
            "lines": lineas_ordenadas,
        }
        lines_actualizado = guardar_json_si_cambia("data/metrobus_lines.json", doc_lines)
        print(f"-> data/metrobus_lines.json: {'ACTUALIZADO' if lines_actualizado else 'SIN CAMBIOS (omitido)'}")

        # -----------------------------------------------------------------
        # ARCHIVO 3 y 4: data/metrobus_shapes.json + data/routes_metrobus.json
        # -----------------------------------------------------------------
        print("3. Extrayendo geometrías y rutas ordenadas por línea...")
        todos_los_shapes = {}
        routes_metrobus = {}
        count_from_api = 0
        count_from_shape = 0

        for linea in lineas_ordenadas:
            code = linea["line_code"]
            r_id = linea["route_id"]
            conc = linea["concesion"]
            long_name = linea.get("route_long_name", "")

            if not r_id or not conc:
                continue

            # Descargar shapes y consultar posible endpoint de stops en paralelo para sentidos 0 y 1
            shape_tasks = [
                fetch_shape_direction(session, sem, r_id, conc, 0),
                fetch_shape_direction(session, sem, r_id, conc, 1),
            ]
            api_stop_tasks = [
                fetch_route_stops_api(session, sem, r_id, conc, 0, valid_stop_ids),
                fetch_route_stops_api(session, sem, r_id, conc, 1, valid_stop_ids),
            ]
            shape_results, api_stop_results = await asyncio.gather(
                asyncio.gather(*shape_tasks),
                asyncio.gather(*api_stop_tasks),
            )

            line_shapes = {}
            dir_coords_map = {}
            for direction, coords, encoded_str in shape_results:
                if encoded_str:
                    line_shapes[str(direction)] = encoded_str
                if coords:
                    dir_coords_map[direction] = coords

            if line_shapes:
                todos_los_shapes[code] = line_shapes

            # Calcular proyección geométrica como respaldo fiable para sentidos sin respuesta API
            projected_by_dir = build_ordered_stops_from_shapes(
                stops_by_line.get(code, []),
                dir_coords_map,
            )

            variants = []
            for direction in (0, 1):
                api_stops, api_headsign = api_stop_results[direction]
                if len(api_stops) >= 2:
                    ordered_stops = api_stops
                    source = "api"
                    count_from_api += 1
                else:
                    ordered_stops = projected_by_dir.get(direction, [])
                    source = "shape_projection"
                    if len(ordered_stops) >= 2:
                        count_from_shape += 1

                if len(ordered_stops) < 2:
                    continue

                coords = dir_coords_map.get(direction, [])
                poly_info = prepare_polyline_xy(coords) if coords else None
                circular = is_shape_circular(coords, poly_info["total_len"]) if poly_info else False

                first_name = stops_by_id.get(ordered_stops[0], {}).get("stop_name", "")
                last_name = stops_by_id.get(ordered_stops[-1], {}).get("stop_name", "")
                headsign = api_headsign or last_name or first_name or long_name or code

                variants.append({
                    "direction": direction,
                    "headsign": headsign,
                    "route_long_name": long_name,
                    "concesion": conc,
                    "circular": circular,
                    "source": source,
                    "stops": ordered_stops,
                })

            if variants:
                routes_metrobus[code] = variants

        shapes_actualizado = guardar_json_si_cambia("data/metrobus_shapes.json", todos_los_shapes)
        print(
            f"-> data/metrobus_shapes.json: "
            f"{'ACTUALIZADO' if shapes_actualizado else 'SIN CAMBIOS (omitido)'} "
            f"({len(todos_los_shapes)} líneas incluidas)"
        )

        routes_actualizado = guardar_json_si_cambia(
            "data/routes_metrobus.json",
            routes_metrobus,
            compact=True,
        )
        print(
            f"-> data/routes_metrobus.json: "
            f"{'ACTUALIZADO' if routes_actualizado else 'SIN CAMBIOS (omitido)'} "
            f"({len(routes_metrobus)} líneas | sentidos API: {count_from_api}, proyección shape: {count_from_shape})"
        )

        print("\nEjecución finalizada con éxito.")


if __name__ == "__main__":
    asyncio.run(main())
