#!/usr/bin/env python3
"""Processa exportação do Strava (ZIP ou pasta extraída) para importação no BioTrack Pro.

Fluxo:
1. Localiza export_49413829.zip (extraindo para ./strava_extracted sem sobrescrever
   arquivos já existentes) ou pasta já extraída (./strava-export, ./strava_extracted, etc.).
2. Lê activities.csv (suportando cabeçalhos PT-BR/EN e colunas duplicadas do Strava)
   e varre activities/ processando .gpx, .gpx.gz, .tcx, .tcx.gz, .fit e .fit.gz
   (usando gzip + fitparse se disponível, com fallback seguro).
3. Normaliza todas as atividades para o schema esperado pelo BioTrack Pro,
   deduplicando por ID da atividade do Strava e preservando itens com manualEdited=True
   se strava_activities_import.json já existir.
4. Salva strava_activities_import.json e exibe resumo estatístico.
"""

from __future__ import annotations

import argparse
import csv
import gzip
import io
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from fitparse import FitFile  # type: ignore

    HAS_FITPARSE = True
except Exception:
    FitFile = None
    HAS_FITPARSE = False


ZIP_DEFAULT_NAME = "export_49413829.zip"
DEFAULT_EXTRACT_DIR = "strava_extracted"
DEFAULT_OUTPUT_JSON = "strava_activities_import.json"
DEFAULT_TZ_OFFSET_HOURS = -3  # America/Sao_Paulo / America/Maceio (UTC-3)

PT_MONTHS = {
    "jan": 1,
    "fev": 2,
    "mar": 3,
    "abr": 4,
    "mai": 5,
    "jun": 6,
    "jul": 7,
    "ago": 8,
    "set": 9,
    "out": 10,
    "nov": 11,
    "dez": 12,
}

EN_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def parse_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    # Trata formatos pt-BR ("7,41" ou "1.234,56") e en-US ("7416.7")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        num = float(s)
        if math.isnan(num) or math.isinf(num):
            return None
        return num
    except ValueError:
        return None


def parse_int(val: Any) -> Optional[int]:
    num = parse_float(val)
    if num is None:
        return None
    return int(round(num))


def parse_strava_date_to_local_ymd(raw_date: str, tz_offset_hours: int = DEFAULT_TZ_OFFSET_HOURS) -> Optional[str]:
    """Converte datas do Strava (PT-BR, EN-US ou ISO UTC) para YYYY-MM-DD no fuso local."""
    if not raw_date:
        return None
    s = raw_date.strip().strip('"')
    tz = timezone(timedelta(hours=tz_offset_hours))

    # 1. Formato ISO 8601 (ex.: 2023-07-25T16:08:27Z ou 2023-07-25T16:08:27+00:00)
    iso_match = re.match(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s)
    if iso_match:
        dt_str = f"{iso_match.group(1)} {iso_match.group(2)}"
        dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M:%S")
        tz_part = iso_match.group(3)
        if tz_part == "Z" or tz_part is None:
            dt = dt.replace(tzinfo=timezone.utc).astimezone(tz)
        else:
            clean_tz = tz_part.replace(":", "")
            sign = 1 if clean_tz[0] == "+" else -1
            oh = int(clean_tz[1:3])
            om = int(clean_tz[3:5])
            src_tz = timezone(timedelta(hours=sign * oh, minutes=sign * om))
            dt = dt.replace(tzinfo=src_tz).astimezone(tz)
        return dt.strftime("%Y-%m-%d")

    # 2. Apenas data YYYY-MM-DD
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s

    # 3. Formato Strava PT-BR: "17 de dez. de 2026, 09:59:46"
    pt_match = re.match(
        r"^(\d{1,2})\s+de\s+([A-Za-zÀ-ÿ]+)\.?\s+de\s+(\d{4}),?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?$",
        s,
        re.IGNORECASE,
    )
    if pt_match:
        day = int(pt_match.group(1))
        mon_key = pt_match.group(2).lower()[:3]
        year = int(pt_match.group(3))
        hour = int(pt_match.group(4))
        minute = int(pt_match.group(5))
        second = int(pt_match.group(6) or 0)
        month = PT_MONTHS.get(mon_key)
        if month:
            dt = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).astimezone(tz)
            return dt.strftime("%Y-%m-%d")

    # 4. Formato Strava EN-US: "Dec 17, 2026, 9:59:46 AM"
    en_match = re.match(
        r"^([A-Za-z]+)\.?\s+(\d{1,2}),\s*(\d{4}),?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?$",
        s,
        re.IGNORECASE,
    )
    if en_match:
        mon_key = en_match.group(1).lower()[:3]
        day = int(en_match.group(2))
        year = int(en_match.group(3))
        hour = int(en_match.group(4))
        minute = int(en_match.group(5))
        second = int(en_match.group(6) or 0)
        ampm = (en_match.group(7) or "").upper()
        if ampm == "PM" and hour < 12:
            hour += 12
        elif ampm == "AM" and hour == 12:
            hour = 0
        month = EN_MONTHS.get(mon_key)
        if month:
            dt = datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).astimezone(tz)
            return dt.strftime("%Y-%m-%d")

    return None


def normalize_activity_type(raw_type: str) -> str:
    """Normaliza modalidade do Strava (PT-BR ou EN) para tipos canônicos."""
    t = (raw_type or "").strip().lower()
    if any(k in t for k in ("corrida", "run", "jog")):
        return "running"
    if any(k in t for k in ("pedalada", "ciclismo", "ride", "cycl", "bike", "biking")):
        return "cycling"
    if any(k in t for k in ("caminhada", "trilha", "walk", "hike", "hiking")):
        return "walking"
    if any(k in t for k in ("elíptico", "eliptico", "elliptical")):
        return "elliptical"
    if any(k in t for k in ("treino", "muscul", "weight", "workout", "strength", "crossfit", "training")):
        return "strength"
    if any(k in t for k in ("natação", "natacao", "swim")):
        return "swimming"
    if any(k in t for k in ("futebol", "soccer", "football", "sport")):
        return "sports"
    return "other"


def estimate_rpe(csv_rpe: Optional[float], avg_hr: Optional[int], act_type: str) -> int:
    """Usa RPE informado no Strava ou estima um valor conservador (1-10) pela FC média."""
    if csv_rpe is not None and 1 <= csv_rpe <= 10:
        return int(round(csv_rpe))
    if avg_hr is not None and avg_hr > 0:
        if avg_hr >= 170:
            return 8
        if avg_hr >= 155:
            return 7
        if avg_hr >= 140:
            return 6
        if avg_hr >= 120:
            return 5
        return 4
    if act_type == "running":
        return 6
    if act_type == "strength":
        return 6
    return 5


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2.0) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2.0) ** 2
    )
    return r * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def locate_and_prepare_source(project_dir: Path) -> Tuple[Path, Optional[Path]]:
    """Localiza o .zip ou pasta já extraída com activities.csv / activities/."""
    zip_candidates = [
        project_dir / ZIP_DEFAULT_NAME,
        project_dir.parent / ZIP_DEFAULT_NAME,
        Path.home() / "Downloads" / ZIP_DEFAULT_NAME,
    ]
    found_zip = next((p for p in zip_candidates if p.is_file()), None)

    if found_zip is not None:
        extract_dir = project_dir / DEFAULT_EXTRACT_DIR
        extract_dir.mkdir(parents=True, exist_ok=True)
        extracted_new = 0
        skipped_existing = 0
        with zipfile.ZipFile(found_zip, "r") as zf:
            for member in zf.infolist():
                target_path = (extract_dir / member.filename).resolve()
                # Proteção contra Zip Slip
                if not str(target_path).startswith(str(extract_dir.resolve())):
                    continue
                if member.is_dir():
                    target_path.mkdir(parents=True, exist_ok=True)
                    continue
                if target_path.exists():
                    skipped_existing += 1
                    continue
                target_path.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(member, "r") as src, open(target_path, "wb") as dst:
                    dst.write(src.read())
                extracted_new += 1
        print(
            f"[ZIP] Localizado {found_zip.name} -> {extract_dir} "
            f"({extracted_new} extraídos, {skipped_existing} preservados sem sobrescrever)."
        )
        return resolve_nested_export_root(extract_dir), found_zip

    # Busca pasta já extraída
    dir_candidates = [
        project_dir / DEFAULT_EXTRACT_DIR,
        project_dir / "strava-export",
        project_dir / "export_49413829",
        project_dir,
    ]
    for cand in dir_candidates:
        if cand.is_dir() and ((cand / "activities.csv").is_file() or (cand / "activities").is_dir()):
            return resolve_nested_export_root(cand), None

    # Busca um nível abaixo no diretório do projeto
    for sub in sorted(project_dir.iterdir()):
        if sub.is_dir() and ((sub / "activities.csv").is_file() or (sub / "activities").is_dir()):
            return resolve_nested_export_root(sub), None

    raise FileNotFoundError(
        f"Não foi encontrado '{ZIP_DEFAULT_NAME}' nem pasta extraída com 'activities.csv' ou 'activities/' em {project_dir}."
    )


def resolve_nested_export_root(base_dir: Path) -> Path:
    if (base_dir / "activities.csv").is_file() or (base_dir / "activities").is_dir():
        return base_dir
    for child in base_dir.iterdir():
        if child.is_dir() and ((child / "activities.csv").is_file() or (child / "activities").is_dir()):
            return child
    return base_dir


def read_text_maybe_gz(path: Path) -> str:
    if path.name.lower().endswith(".gz"):
        with gzip.open(path, "rb") as f:
            raw = f.read()
    else:
        raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def local_tag(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1]
    return tag


def parse_gpx_file(path: Path, tz_offset_hours: int) -> Dict[str, Any]:
    xml_text = read_text_maybe_gz(path).lstrip()
    root = ET.fromstring(xml_text)

    name: Optional[str] = None
    sport: Optional[str] = None
    first_time: Optional[datetime] = None
    last_time: Optional[datetime] = None
    total_dist_km = 0.0
    total_ele_gain = 0.0
    hr_values: List[int] = []

    prev_lat: Optional[float] = None
    prev_lon: Optional[float] = None
    prev_ele: Optional[float] = None

    for elem in root.iter():
        t = local_tag(elem.tag)
        if t == "name" and name is None and elem.text and elem.text.strip():
            cand = elem.text.strip()
            if cand.upper() != "TODO":
                name = cand
        elif t == "type" and sport is None and elem.text and elem.text.strip():
            sport = elem.text.strip()
        elif t == "trkpt":
            lat = parse_float(elem.attrib.get("lat"))
            lon = parse_float(elem.attrib.get("lon"))
            ele: Optional[float] = None
            for child in elem.iter():
                ct = local_tag(child.tag)
                if ct == "ele" and child.text:
                    ele = parse_float(child.text)
                elif ct == "time" and child.text:
                    ts = child.text.strip()
                    try:
                        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                        if first_time is None or dt < first_time:
                            first_time = dt
                        if last_time is None or dt > last_time:
                            last_time = dt
                    except ValueError:
                        pass
                elif ct.lower() == "hr" and child.text:
                    hr_val = parse_int(child.text)
                    if hr_val is not None and 35 <= hr_val <= 235:
                        hr_values.append(hr_val)

            if lat is not None and lon is not None and prev_lat is not None and prev_lon is not None:
                seg_km = haversine_km(prev_lat, prev_lon, lat, lon)
                if seg_km < 5.0:  # evita saltos absurdos de GPS
                    total_dist_km += seg_km
            if ele is not None and prev_ele is not None:
                diff = ele - prev_ele
                if 0.5 < diff < 30.0:
                    total_ele_gain += diff

            if lat is not None and lon is not None:
                prev_lat, prev_lon = lat, lon
            if ele is not None:
                prev_ele = ele

    date_str = None
    if first_time is not None:
        tz = timezone(timedelta(hours=tz_offset_hours))
        if first_time.tzinfo is None:
            first_time = first_time.replace(tzinfo=timezone.utc)
        date_str = first_time.astimezone(tz).strftime("%Y-%m-%d")

    duration_min = None
    if first_time is not None and last_time is not None and last_time > first_time:
        duration_min = round((last_time - first_time).total_seconds() / 60.0, 2)

    return {
        "date": date_str,
        "type": normalize_activity_type(sport or "") if sport else None,
        "name": name,
        "distanceKm": round(total_dist_km, 2) if total_dist_km > 0 else None,
        "durationMin": duration_min,
        "elevationGainM": round(total_ele_gain, 1) if total_ele_gain > 0 else None,
        "avgHr": int(round(sum(hr_values) / len(hr_values))) if hr_values else None,
        "maxHr": max(hr_values) if hr_values else None,
    }


def parse_tcx_file(path: Path, tz_offset_hours: int) -> Dict[str, Any]:
    xml_text = read_text_maybe_gz(path).lstrip()
    root = ET.fromstring(xml_text)

    sport: Optional[str] = None
    date_str: Optional[str] = None
    lap_time_sec = 0.0
    lap_dist_m = 0.0
    lap_avg_hrs: List[float] = []
    lap_max_hrs: List[int] = []
    tp_hrs: List[int] = []
    first_time: Optional[datetime] = None
    last_time: Optional[datetime] = None
    prev_alt: Optional[float] = None
    ele_gain = 0.0

    for elem in root.iter():
        t = local_tag(elem.tag)
        if t == "Activity" and sport is None:
            sport = elem.attrib.get("Sport")
        elif t == "Id" and date_str is None and elem.text:
            date_str = parse_strava_date_to_local_ymd(elem.text.strip(), tz_offset_hours)
        elif t == "Lap":
            if date_str is None and elem.attrib.get("StartTime"):
                date_str = parse_strava_date_to_local_ymd(elem.attrib["StartTime"], tz_offset_hours)
            for child in list(elem):
                ct = local_tag(child.tag)
                if ct == "TotalTimeSeconds" and child.text:
                    v = parse_float(child.text)
                    if v and v > 0:
                        lap_time_sec += v
                elif ct == "DistanceMeters" and child.text:
                    v = parse_float(child.text)
                    if v and v > 0:
                        lap_dist_m += v
                elif ct == "AverageHeartRateBpm":
                    for sub in child.iter():
                        if local_tag(sub.tag) == "Value" and sub.text:
                            v = parse_float(sub.text)
                            if v and 35 <= v <= 235:
                                lap_avg_hrs.append(v)
                elif ct == "MaximumHeartRateBpm":
                    for sub in child.iter():
                        if local_tag(sub.tag) == "Value" and sub.text:
                            v = parse_int(sub.text)
                            if v and 35 <= v <= 235:
                                lap_max_hrs.append(v)
        elif t == "Trackpoint":
            for child in list(elem):
                ct = local_tag(child.tag)
                if ct == "Time" and child.text:
                    try:
                        dt = datetime.fromisoformat(child.text.strip().replace("Z", "+00:00"))
                        if first_time is None or dt < first_time:
                            first_time = dt
                        if last_time is None or dt > last_time:
                            last_time = dt
                    except ValueError:
                        pass
                elif ct == "AltitudeMeters" and child.text:
                    alt = parse_float(child.text)
                    if alt is not None:
                        if prev_alt is not None:
                            diff = alt - prev_alt
                            if 0.5 < diff < 30.0:
                                ele_gain += diff
                        prev_alt = alt
                elif ct == "HeartRateBpm":
                    for sub in child.iter():
                        if local_tag(sub.tag) == "Value" and sub.text:
                            v = parse_int(sub.text)
                            if v and 35 <= v <= 235:
                                tp_hrs.append(v)

    if date_str is None and first_time is not None:
        tz = timezone(timedelta(hours=tz_offset_hours))
        if first_time.tzinfo is None:
            first_time = first_time.replace(tzinfo=timezone.utc)
        date_str = first_time.astimezone(tz).strftime("%Y-%m-%d")

    duration_min: Optional[float] = None
    if lap_time_sec > 0:
        duration_min = round(lap_time_sec / 60.0, 2)
    elif first_time is not None and last_time is not None and last_time > first_time:
        duration_min = round((last_time - first_time).total_seconds() / 60.0, 2)

    avg_hr: Optional[int] = None
    if tp_hrs:
        avg_hr = int(round(sum(tp_hrs) / len(tp_hrs)))
    elif lap_avg_hrs:
        avg_hr = int(round(sum(lap_avg_hrs) / len(lap_avg_hrs)))

    max_hr: Optional[int] = None
    if tp_hrs:
        max_hr = max(tp_hrs)
    elif lap_max_hrs:
        max_hr = max(lap_max_hrs)

    return {
        "date": date_str,
        "type": normalize_activity_type(sport or "") if sport else None,
        "name": None,
        "distanceKm": round(lap_dist_m / 1000.0, 2) if lap_dist_m > 0 else None,
        "durationMin": duration_min,
        "elevationGainM": round(ele_gain, 1) if ele_gain > 0 else None,
        "avgHr": avg_hr,
        "maxHr": max_hr,
    }


def parse_fit_file(path: Path, tz_offset_hours: int) -> Optional[Dict[str, Any]]:
    if not HAS_FITPARSE or FitFile is None:
        return None
    try:
        if path.name.lower().endswith(".gz"):
            with gzip.open(path, "rb") as f:
                raw_bytes = f.read()
        else:
            raw_bytes = path.read_bytes()

        fitfile = FitFile(io.BytesIO(raw_bytes))
        sport: Optional[str] = None
        start_time: Optional[datetime] = None
        total_dist_m: Optional[float] = None
        total_time_s: Optional[float] = None
        total_ascent: Optional[float] = None
        avg_hr: Optional[int] = None
        max_hr: Optional[int] = None

        for msg in fitfile.get_messages("session"):
            vals = {d.name: d.value for d in msg}
            if vals.get("sport") and sport is None:
                sport = str(vals["sport"])
            if vals.get("start_time") and start_time is None and isinstance(vals["start_time"], datetime):
                start_time = vals["start_time"]
            if vals.get("total_distance") is not None:
                total_dist_m = parse_float(vals["total_distance"])
            if vals.get("total_timer_time") is not None:
                total_time_s = parse_float(vals["total_timer_time"])
            elif vals.get("total_elapsed_time") is not None:
                total_time_s = parse_float(vals["total_elapsed_time"])
            if vals.get("total_ascent") is not None:
                total_ascent = parse_float(vals["total_ascent"])
            if vals.get("avg_heart_rate") is not None:
                avg_hr = parse_int(vals["avg_heart_rate"])
            if vals.get("max_heart_rate") is not None:
                max_hr = parse_int(vals["max_heart_rate"])

        # Fallback para records se faltar FC ou timestamp
        if avg_hr is None or start_time is None:
            rec_hrs: List[int] = []
            for msg in fitfile.get_messages("record"):
                vals = {d.name: d.value for d in msg}
                if start_time is None and isinstance(vals.get("timestamp"), datetime):
                    start_time = vals["timestamp"]
                hr = parse_int(vals.get("heart_rate"))
                if hr is not None and 35 <= hr <= 235:
                    rec_hrs.append(hr)
            if avg_hr is None and rec_hrs:
                avg_hr = int(round(sum(rec_hrs) / len(rec_hrs)))
            if max_hr is None and rec_hrs:
                max_hr = max(rec_hrs)

        date_str = None
        if start_time is not None:
            tz = timezone(timedelta(hours=tz_offset_hours))
            if start_time.tzinfo is None:
                start_time = start_time.replace(tzinfo=timezone.utc)
            date_str = start_time.astimezone(tz).strftime("%Y-%m-%d")

        return {
            "date": date_str,
            "type": normalize_activity_type(sport or "") if sport else None,
            "name": None,
            "distanceKm": round(total_dist_m / 1000.0, 2) if total_dist_m and total_dist_m > 0 else None,
            "durationMin": round(total_time_s / 60.0, 2) if total_time_s and total_time_s > 0 else None,
            "elevationGainM": round(total_ascent, 1) if total_ascent and total_ascent > 0 else None,
            "avgHr": avg_hr,
            "maxHr": max_hr,
        }
    except Exception:
        return None


def find_header_indices(headers: List[str]) -> Dict[str, List[int]]:
    """Mapeia nomes normalizados de colunas para todos os seus índices (trata colunas duplicadas)."""
    idx_map: Dict[str, List[int]] = {}
    for i, h in enumerate(headers):
        key = h.strip().lower()
        idx_map.setdefault(key, []).append(i)
    return idx_map


def get_col(row: List[str], idx_map: Dict[str, List[int]], names: Tuple[str, ...], occurrence: int = 0) -> str:
    for name in names:
        indices = idx_map.get(name.lower())
        if indices:
            pos = indices[occurrence] if occurrence < len(indices) else indices[-1]
            if pos < len(row):
                val = row[pos].strip()
                if val:
                    return val
    return ""


def parse_activities_csv(
    csv_path: Path, tz_offset_hours: int
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Lê activities.csv retornando (atividades_por_id, mapa_basename_arquivo_para_id)."""
    activities_by_id: Dict[str, Dict[str, Any]] = {}
    filename_to_id: Dict[str, str] = {}

    content: Optional[str] = None
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            content = csv_path.read_text(encoding=enc)
            break
        except UnicodeDecodeError:
            continue
    if content is None:
        return activities_by_id, filename_to_id

    reader = csv.reader(io.StringIO(content))
    headers = next(reader, None)
    if not headers:
        return activities_by_id, filename_to_id

    idx_map = find_header_indices(headers)

    for row in reader:
        if not row or all(not c.strip() for c in row):
            continue

        act_id = get_col(row, idx_map, ("ID da atividade", "Activity ID"))
        if not act_id:
            continue

        raw_date = get_col(row, idx_map, ("Data da atividade", "Activity Date"))
        date_str = parse_strava_date_to_local_ymd(raw_date, tz_offset_hours) or ""

        name = get_col(row, idx_map, ("Nome da atividade", "Activity Name")) or "Atividade Strava"
        raw_type = get_col(row, idx_map, ("Tipo de atividade", "Activity Type"))
        norm_type = normalize_activity_type(raw_type)

        # Duração: prefere Tempo de movimentação (segundos), fallback Tempo decorrido
        moving_sec = parse_float(get_col(row, idx_map, ("Tempo de movimentação", "Moving Time")))
        elapsed_sec = parse_float(get_col(row, idx_map, ("Tempo decorrido", "Elapsed Time"), occurrence=0))
        dur_sec = moving_sec if (moving_sec is not None and moving_sec > 0) else (elapsed_sec or 0.0)
        duration_min = round(dur_sec / 60.0, 2) if dur_sec > 0 else 0.0

        # Distância: Strava tem 2 colunas "Distância" / "Distance":
        # ocorrência 0 = km (com vírgula em PT-BR), ocorrência 1 = metros (mais precisa!)
        dist_m = None
        dist_cols = idx_map.get("distância") or idx_map.get("distance") or []
        if len(dist_cols) >= 2 and dist_cols[1] < len(row) and row[dist_cols[1]].strip():
            dist_m = parse_float(row[dist_cols[1]])
        if dist_m is not None and dist_m > 0:
            distance_km = round(dist_m / 1000.0, 2)
        else:
            dist_km_raw = parse_float(get_col(row, idx_map, ("Distância", "Distance"), occurrence=0))
            distance_km = round(dist_km_raw, 2) if (dist_km_raw is not None and dist_km_raw > 0) else 0.0

        ele_gain = parse_float(get_col(row, idx_map, ("Ganho de elevação", "Elevation Gain")))
        elevation_gain_m = round(ele_gain, 1) if (ele_gain is not None and ele_gain > 0) else 0.0

        avg_hr_val = parse_int(get_col(row, idx_map, ("Frequência cardíaca média", "Average Heart Rate")))
        avg_hr = avg_hr_val if (avg_hr_val is not None and 35 <= avg_hr_val <= 235) else None

        max_hr_val = parse_int(
            get_col(row, idx_map, ("Frequência cardíaca máxima", "Max Heart Rate"), occurrence=1)
            or get_col(row, idx_map, ("Frequência cardíaca máxima", "Max Heart Rate"), occurrence=0)
        )
        max_hr = max_hr_val if (max_hr_val is not None and 35 <= max_hr_val <= 235) else None

        csv_rpe = parse_float(get_col(row, idx_map, ("Percepção de esforço", "Perceived Exertion")))
        rpe = estimate_rpe(csv_rpe, avg_hr, norm_type)

        desc = get_col(row, idx_map, ("Descrição da atividade", "Activity Description"))
        priv_note = get_col(row, idx_map, ("Observação privada da atividade", "Activity Private Note"))
        notes_parts = [p for p in (desc, priv_note) if p]
        notes = " | ".join(notes_parts)

        rel_file = get_col(row, idx_map, ("Nome do arquivo", "Filename"))
        if rel_file:
            base = os.path.basename(rel_file.replace("\\", "/")).lower()
            filename_to_id[base] = act_id

        activities_by_id[act_id] = {
            "id": str(act_id),
            "source": "strava",
            "manualEdited": False,
            "includeInVo2": True,
            "date": date_str,
            "type": norm_type,
            "name": name,
            "distanceKm": distance_km,
            "durationMin": duration_min,
            "elevationGainM": elevation_gain_m,
            "avgHr": avg_hr,
            "maxHr": max_hr,
            "rpe": rpe,
            "notes": notes,
        }

    return activities_by_id, filename_to_id


def strip_activity_extensions(filename: str) -> str:
    lower = filename.lower()
    for ext in (".gpx.gz", ".tcx.gz", ".fit.gz", ".gpx", ".tcx", ".fit"):
        if lower.endswith(ext):
            return filename[: -len(ext)]
    return Path(filename).stem


def process_activity_files(
    activities_dir: Path,
    activities_by_id: Dict[str, Dict[str, Any]],
    filename_to_id: Dict[str, str],
    tz_offset_hours: int,
) -> Dict[str, int]:
    stats = {
        "files_scanned": 0,
        "files_parsed": 0,
        "enriched_from_files": 0,
        "added_from_files": 0,
        "fit_skipped_no_lib": 0,
        "parse_errors": 0,
    }

    if not activities_dir.is_dir():
        return stats

    supported_suffixes = (".gpx", ".gpx.gz", ".tcx", ".tcx.gz", ".fit", ".fit.gz")

    for file_path in sorted(activities_dir.iterdir()):
        if not file_path.is_file():
            continue
        lname = file_path.name.lower()
        if not lname.endswith(supported_suffixes):
            continue

        stats["files_scanned"] += 1
        linked_id = filename_to_id.get(lname)
        existing = activities_by_id.get(linked_id) if linked_id else None

        # Se já temos todos os campos essenciais via CSV, só precisamos parsear o arquivo
        # quando falta informação (FC, distância, duração, elevação ou data) ou quando é arquivo órfão.
        needs_parse = (
            existing is None
            or not existing.get("date")
            or existing.get("avgHr") is None
            or existing.get("maxHr") is None
            or (existing.get("distanceKm", 0) == 0 and existing.get("type") in ("running", "cycling", "walking"))
            or existing.get("durationMin", 0) == 0
            or (existing.get("elevationGainM", 0) == 0 and existing.get("type") in ("running", "cycling", "walking"))
        )

        if not needs_parse:
            continue

        parsed: Optional[Dict[str, Any]] = None
        try:
            if lname.endswith((".gpx", ".gpx.gz")):
                parsed = parse_gpx_file(file_path, tz_offset_hours)
            elif lname.endswith((".tcx", ".tcx.gz")):
                parsed = parse_tcx_file(file_path, tz_offset_hours)
            elif lname.endswith((".fit", ".fit.gz")):
                if not HAS_FITPARSE:
                    stats["fit_skipped_no_lib"] += 1
                    continue
                parsed = parse_fit_file(file_path, tz_offset_hours)
        except Exception:
            stats["parse_errors"] += 1
            continue

        if not parsed:
            continue

        stats["files_parsed"] += 1

        if existing is not None:
            changed = False
            if not existing.get("date") and parsed.get("date"):
                existing["date"] = parsed["date"]
                changed = True
            if existing.get("avgHr") is None and parsed.get("avgHr") is not None:
                existing["avgHr"] = parsed["avgHr"]
                existing["rpe"] = estimate_rpe(None, existing["avgHr"], existing["type"])
                changed = True
            if existing.get("maxHr") is None and parsed.get("maxHr") is not None:
                existing["maxHr"] = parsed["maxHr"]
                changed = True
            if (existing.get("distanceKm") or 0) <= 0 and (parsed.get("distanceKm") or 0) > 0:
                existing["distanceKm"] = parsed["distanceKm"]
                changed = True
            if (existing.get("durationMin") or 0) <= 0 and (parsed.get("durationMin") or 0) > 0:
                existing["durationMin"] = parsed["durationMin"]
                changed = True
            if (existing.get("elevationGainM") or 0) <= 0 and (parsed.get("elevationGainM") or 0) > 0:
                existing["elevationGainM"] = parsed["elevationGainM"]
                changed = True
            if changed:
                stats["enriched_from_files"] += 1
        else:
            act_id = strip_activity_extensions(file_path.name)
            if act_id in activities_by_id:
                continue
            act_type = parsed.get("type") or "other"
            avg_hr = parsed.get("avgHr")
            activities_by_id[act_id] = {
                "id": str(act_id),
                "source": "strava",
                "manualEdited": False,
                "includeInVo2": True,
                "date": parsed.get("date") or "",
                "type": act_type,
                "name": parsed.get("name") or f"Atividade Strava ({act_id})",
                "distanceKm": parsed.get("distanceKm") or 0.0,
                "durationMin": parsed.get("durationMin") or 0.0,
                "elevationGainM": parsed.get("elevationGainM") or 0.0,
                "avgHr": avg_hr,
                "maxHr": parsed.get("maxHr"),
                "rpe": estimate_rpe(None, avg_hr, act_type),
                "notes": f"Importado de {file_path.name}",
            }
            stats["added_from_files"] += 1

    return stats


def merge_preserving_manual_edits(
    output_path: Path, new_activities: Dict[str, Dict[str, Any]]
) -> Tuple[List[Dict[str, Any]], int]:
    """Preserva atividades já marcadas como manualEdited=True no JSON de saída, se existir."""
    preserved_count = 0
    merged = dict(new_activities)

    if output_path.is_file():
        try:
            existing_raw = json.loads(output_path.read_text(encoding="utf-8"))
            existing_list = (
                existing_raw
                if isinstance(existing_raw, list)
                else existing_raw.get("activities", [])
                if isinstance(existing_raw, dict)
                else []
            )
            for item in existing_list:
                if not isinstance(item, dict):
                    continue
                item_id = str(item.get("id", "")).strip()
                if item_id and (item.get("manualEdited") or item.get("manuallyEdited")):
                    merged[item_id] = item
                    preserved_count += 1
        except Exception:
            pass

    ordered = sorted(
        merged.values(),
        key=lambda a: (a.get("date") or "", str(a.get("id") or "")),
        reverse=True,
    )
    return ordered, preserved_count


def main() -> int:
    parser = argparse.ArgumentParser(description="Processa exportação do Strava para o BioTrack Pro.")
    parser.add_argument("--project-dir", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--tz-offset", type=int, default=DEFAULT_TZ_OFFSET_HOURS)
    args = parser.parse_args()

    project_dir: Path = args.project_dir.resolve()
    output_path: Path = (args.output or (project_dir / DEFAULT_OUTPUT_JSON)).resolve()

    source_dir, used_zip = locate_and_prepare_source(project_dir)
    csv_path = source_dir / "activities.csv"
    activities_dir = source_dir / "activities"

    print(f"[INFO] Pasta de origem Strava: {source_dir}")
    print(f"[INFO] fitparse disponível: {'Sim' if HAS_FITPARSE else 'Não (fallback seguro via CSV/XML ativo)'}")

    activities_by_id: Dict[str, Dict[str, Any]] = {}
    filename_to_id: Dict[str, str] = {}

    if csv_path.is_file():
        activities_by_id, filename_to_id = parse_activities_csv(csv_path, args.tz_offset)
        print(f"[CSV]  {len(activities_by_id)} atividades lidas de {csv_path.name}")
    else:
        print("[CSV]  activities.csv não encontrado; processando apenas arquivos de activities/.")

    file_stats = process_activity_files(activities_dir, activities_by_id, filename_to_id, args.tz_offset)

    final_list, preserved_manual = merge_preserving_manual_edits(output_path, activities_by_id)
    output_path.write_text(json.dumps(final_list, ensure_ascii=False, indent=2), encoding="utf-8")

    # Resumo estatístico
    type_counts = Counter(a.get("type", "other") for a in final_list)
    valid_hr_dist = [
        a
        for a in final_list
        if (a.get("avgHr") is not None and a["avgHr"] > 0) and (a.get("distanceKm") or 0) > 0
    ]
    vo2_aerobic_ready = [
        a
        for a in valid_hr_dist
        if a.get("type") in ("running", "cycling", "walking")
        and (a.get("durationMin") or 0) >= 10
        and a.get("includeInVo2", True)
    ]

    print("\n================ RESUMO STRAVA -> BIOTRACK PRO ================")
    print(f"Arquivo gerado:                  {output_path}")
    print(f"Total de atividades processadas: {len(final_list)}")
    print(f"Arquivos varridos em activities/: {file_stats['files_scanned']}")
    print(f"  - Enriquecidos via GPX/TCX/FIT: {file_stats['enriched_from_files']}")
    print(f"  - Adicionados de arquivos órfãos: {file_stats['added_from_files']}")
    if file_stats["fit_skipped_no_lib"]:
        print(f"  - .fit/.fit.gz via fallback CSV: {file_stats['fit_skipped_no_lib']}")
    if file_stats["parse_errors"]:
        print(f"  - Falhas de parse ignoradas com segurança: {file_stats['parse_errors']}")
    if preserved_manual:
        print(f"  - Edições manuais preservadas: {preserved_manual}")

    print("\nDistribuição por modalidade:")
    for mod, cnt in type_counts.most_common():
        print(f"  - {mod:<12}: {cnt}")

    print("\nElegibilidade para VO2 máx:")
    print(f"  - Com FC média e distância > 0 válidas: {len(valid_hr_dist)}")
    print(f"  - Aeróbicas (corrida/bike/caminhada) >= 10 min com FC + distância: {len(vo2_aerobic_ready)}")
    print("===============================================================")
    return 0


if __name__ == "__main__":
    sys.exit(main())
