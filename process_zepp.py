#!/usr/bin/env python3
"""Processa exportação do app Zepp (Amazfit/Huami) para o BioTrack Pro.

Lê:
- USER/*.csv (perfil: sexo, altura, peso, nascimento)
- BODY/*.csv (histórico de peso e IMC)
- HEALTH_DATA/*.csv (medidas corporais: cintura, peito, braço, coxa, etc.)
- ACTIVITY/*.csv (passos diários, distância, calorias ativas)
- SLEEP/*.csv (sono profundo, leve, REM, acordado, início/fim)
- HEARTRATE/*.csv e HEARTRATE_AUTO/*.csv (FC de repouso/mínima diária e enriquecimento)
- SPORT/*.csv (todas as atividades/treinos), cruzando opcionalmente com
  strava-export/activities.csv (por timestamp ±120s) para enriquecer FC média/máx
  e ganho de elevação que o SPORT.csv do Zepp não exporta.

Salva o resultado em zepp_data_import.json.
"""

from __future__ import annotations

import csv
import glob
import json
import math
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

TZ_OFFSET_HOURS = -3  # America/Sao_Paulo / America/Maceio (UTC-3)
LOCAL_TZ = timezone(timedelta(hours=TZ_OFFSET_HOURS))

# Mapeamento oficial de códigos de esporte do Zepp / Huami
ZEPP_SPORT_MAP: Dict[str, Tuple[str, str, str]] = {
    # code: (canonical_type, biotrack_modality, default_pt_name)
    "1": ("running", "run_outdoor", "Corrida ao ar livre"),
    "6": ("walking", "walk_cardio", "Caminhada"),
    "7": ("running", "run_outdoor", "Corrida em trilha"),
    "8": ("running", "run_treadmill", "Corrida na esteira"),
    "9": ("cycling", "bike_commute", "Ciclismo ao ar livre"),
    "10": ("cycling", "bike_commute", "Ciclismo indoor"),
    "12": ("elliptical", "elliptical", "Elíptico"),
    "14": ("swimming", "swimming", "Natação piscina"),
    "15": ("swimming", "swimming", "Natação águas abertas"),
    "16": ("strength", "strength_vig", "Musculação / Treino"),
    "18": ("sports", "run_outdoor", "Futebol"),
    "22": ("walking", "walk_cardio", "Trilha / Caminhada"),
}

PT_MONTHS = {
    "jan": 1, "fev": 2, "mar": 3, "abr": 4, "mai": 5, "jun": 6,
    "jul": 7, "ago": 8, "set": 9, "out": 10, "nov": 11, "dez": 12,
}


def parse_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("null", "nan", "--"):
        return None
    if "," in s and "." in s:
        s = s.replace(".", "").replace(",", ".") if s.rfind(",") > s.rfind(".") else s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        v = float(s)
        return None if (math.isnan(v) or math.isinf(v)) else v
    except ValueError:
        return None


def parse_int(val: Any) -> Optional[int]:
    v = parse_float(val)
    return int(round(v)) if v is not None else None


def parse_zepp_utc_ts(raw: str) -> Optional[datetime]:
    s = (raw or "").strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def parse_strava_pt_utc(raw: str) -> Optional[datetime]:
    s = (raw or "").strip().strip('"')
    m = re.match(
        r"^(\d{1,2})\s+de\s+([A-Za-zÀ-ÿ]+)\.?\s+de\s+(\d{4}),?\s+(\d{1,2}):(\d{2})(?::(\d{2}))?$",
        s,
        re.IGNORECASE,
    )
    if not m:
        return None
    mon = PT_MONTHS.get(m.group(2).lower()[:3])
    if not mon:
        return None
    return datetime(
        int(m.group(3)), mon, int(m.group(1)),
        int(m.group(4)), int(m.group(5)), int(m.group(6) or 0),
        tzinfo=timezone.utc,
    )


def estimate_rpe(avg_hr: Optional[int], act_type: str) -> int:
    if avg_hr and avg_hr > 0:
        if avg_hr >= 170:
            return 8
        if avg_hr >= 155:
            return 7
        if avg_hr >= 140:
            return 6
        if avg_hr >= 120:
            return 5
        return 4
    return 6 if act_type in ("running", "strength") else 5


def first_csv(zepp_dir: Path, folder: str) -> Optional[Path]:
    matches = sorted((zepp_dir / folder).glob("*.csv"))
    return matches[0] if matches else None


def load_strava_enrichment_index(strava_csv: Path) -> List[Dict[str, Any]]:
    """Indexa atividades do Strava por epoch UTC para enriquecer FC e elevação nos treinos do Zepp."""
    index: List[Dict[str, Any]] = []
    if not strava_csv.is_file():
        return index
    with strava_csv.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        headers = next(reader, None)
        if not headers:
            return index
        idx_map: Dict[str, List[int]] = {}
        for i, h in enumerate(headers):
            idx_map.setdefault(h.strip().lower(), []).append(i)

        def col(row: List[str], name: str, occ: int = 0) -> str:
            arr = idx_map.get(name.lower())
            if not arr:
                return ""
            p = arr[occ] if occ < len(arr) else arr[-1]
            return row[p].strip() if p < len(row) else ""

        for row in reader:
            if not row:
                continue
            dt = parse_strava_pt_utc(col(row, "Data da atividade"))
            if not dt:
                continue
            avg_hr = parse_int(col(row, "Frequência cardíaca média"))
            max_hr = parse_int(col(row, "Frequência cardíaca máxima", 1) or col(row, "Frequência cardíaca máxima", 0))
            ele = parse_float(col(row, "Ganho de elevação"))
            index.append({
                "epoch": dt.timestamp(),
                "stravaId": col(row, "ID da atividade"),
                "name": col(row, "Nome da atividade"),
                "avgHr": avg_hr if (avg_hr and 35 <= avg_hr <= 235) else None,
                "maxHr": max_hr if (max_hr and 35 <= max_hr <= 235) else None,
                "elevationGainM": round(ele, 1) if (ele and ele > 0) else 0.0,
            })
    return index


def main() -> int:
    project_dir = Path(__file__).resolve().parent
    zepp_dir = project_dir / "zepp-export"
    if not zepp_dir.is_dir():
        print(f"[ERRO] Pasta {zepp_dir} não encontrada.", file=sys.stderr)
        return 1

    # 1. USER
    profile: Dict[str, Any] = {}
    user_csv = first_csv(zepp_dir, "USER")
    if user_csv:
        with user_csv.open("r", encoding="utf-8-sig", newline="") as f:
            row = next(csv.DictReader(f), None)
            if row:
                bday = (row.get("birthday") or "").strip()
                age = 32
                if re.match(r"^\d{4}-\d{2}", bday):
                    by, bm = int(bday[:4]), int(bday[5:7])
                    now = datetime.now(LOCAL_TZ)
                    age = now.year - by - (1 if now.month < bm else 0)
                profile = {
                    "name": (row.get("nickName") or "").strip(),
                    "sex": "M" if str(row.get("gender")) == "1" else "F",
                    "height": parse_float(row.get("height")) or 175.0,
                    "weight": parse_float(row.get("weight")) or 85.5,
                    "birthday": bday,
                    "age": age,
                }

    # 2. BODY
    body_history: List[Dict[str, Any]] = []
    body_csv = first_csv(zepp_dir, "BODY")
    if body_csv:
        with body_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                dt = parse_zepp_utc_ts(row.get("time", ""))
                w = parse_float(row.get("weight"))
                if dt and w and w > 20:
                    bmi = parse_float(row.get("bmi"))
                    body_history.append({
                        "date": dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d"),
                        "weight": round(w, 1),
                        "bmi": round(bmi, 1) if bmi else None,
                    })
    body_history.sort(key=lambda x: x["date"])

    # 3. HEALTH_DATA (circunferências)
    measurements: List[Dict[str, Any]] = []
    hd_csv = first_csv(zepp_dir, "HEALTH_DATA")
    if hd_csv:
        by_date: Dict[str, Dict[str, Any]] = {}
        with hd_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                d = (row.get("date") or "").strip()
                if not d:
                    continue
                rec = by_date.setdefault(d, {"date": d})
                for k in ("waist", "chest", "arm", "thigh", "calf", "hip"):
                    v = parse_float(row.get(k))
                    if v and v > 0:
                        rec[k] = round(v, 1)
        measurements = sorted(by_date.values(), key=lambda x: x["date"])

    # 4. Daily Health (ACTIVITY + SLEEP + HEARTRATE)
    daily_health: Dict[str, Dict[str, Any]] = {}

    act_csv = first_csv(zepp_dir, "ACTIVITY")
    if act_csv:
        with act_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                d = (row.get("date") or "").strip()
                if not d:
                    continue
                rec = daily_health.setdefault(d, {})
                rec["steps"] = parse_int(row.get("steps")) or 0
                rec["distanceM"] = parse_int(row.get("distance")) or 0
                rec["activeCal"] = parse_int(row.get("calories")) or 0

    sleep_csv = first_csv(zepp_dir, "SLEEP")
    if sleep_csv:
        with sleep_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                d = (row.get("date") or "").strip()
                if not d:
                    continue
                deep = parse_int(row.get("deepSleepTime")) or 0
                light = parse_int(row.get("shallowSleepTime")) or 0
                rem = parse_int(row.get("REMTime")) or 0
                wake = parse_int(row.get("wakeTime")) or 0
                if deep + light + rem > 0:
                    rec = daily_health.setdefault(d, {})
                    rec["deepMin"] = deep
                    rec["lightMin"] = light
                    rec["remMin"] = rem
                    rec["wakeMin"] = wake

    hr_csv = first_csv(zepp_dir, "HEARTRATE")
    if hr_csv:
        hr_by_day: Dict[str, List[int]] = {}
        with hr_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                dt = parse_zepp_utc_ts(row.get("time", ""))
                hr = parse_int(row.get("heartRate"))
                if dt and hr and 35 <= hr <= 220:
                    d = dt.astimezone(LOCAL_TZ).strftime("%Y-%m-%d")
                    hr_by_day.setdefault(d, []).append(hr)
        for d, vals in hr_by_day.items():
            daily_health.setdefault(d, {})["restHr"] = min(vals)

    # 5. SPORT workouts + cross-enrichment from Strava CSV (for HR & elevation)
    strava_idx = load_strava_enrichment_index(project_dir / "strava-export" / "activities.csv")
    workouts: List[Dict[str, Any]] = []
    enriched_hr = 0

    sport_csv = first_csv(zepp_dir, "SPORT")
    if sport_csv:
        with sport_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                dt = parse_zepp_utc_ts(row.get("startTime", ""))
                if not dt:
                    continue
                epoch = int(dt.timestamp())
                local_dt = dt.astimezone(LOCAL_TZ)
                date_str = local_dt.strftime("%Y-%m-%d")
                code = (row.get("type") or "").strip()
                act_type, modality, default_name = ZEPP_SPORT_MAP.get(code, ("other", "walk_cardio", f"Treino Zepp ({code})"))

                dur_sec = parse_float(row.get("sportTime(s)")) or 0.0
                dur_min = round(dur_sec / 60.0, 2) if dur_sec > 0 else 0.0
                dist_m = parse_float(row.get("distance(m)")) or 0.0
                dist_km = round(dist_m / 1000.0, 2) if dist_m > 0 else 0.0
                kcal = parse_int(row.get("calories(kcal)")) or 0
                raw_min_pace = parse_float(row.get("minPace(/meter)"))
                avg_pace_sec_km = round(dur_sec / dist_km, 1) if (dur_sec > 0 and dist_km > 0) else None
                best_pace_sec_km = None
                if raw_min_pace and 0.04 <= raw_min_pace <= 12.0 and dist_km > 0:
                    cand = round(raw_min_pace * 1000.0, 1)
                    if avg_pace_sec_km is None or cand <= avg_pace_sec_km:
                        best_pace_sec_km = cand
                    else:
                        best_pace_sec_km = avg_pace_sec_km

                if act_type == "cycling" and dur_min > 0 and dist_km > 0:
                    avg_spd = dist_km / (dur_min / 60.0)
                    modality = "bike_road" if avg_spd > 22 else "bike_commute"

                # Enriquecimento por timestamp (±120s) com dados de FC/elevação do Strava
                avg_hr = None
                max_hr = None
                ele_gain = 0.0
                title = default_name
                best_match = None
                best_diff = 121.0
                for s in strava_idx:
                    diff = abs(s["epoch"] - epoch)
                    if diff < best_diff:
                        best_diff = diff
                        best_match = s
                if best_match:
                    if best_match["avgHr"]:
                        avg_hr = best_match["avgHr"]
                        max_hr = best_match["maxHr"] or avg_hr
                        enriched_hr += 1
                    if best_match["elevationGainM"] > 0:
                        ele_gain = best_match["elevationGainM"]
                    if best_match["name"]:
                        title = best_match["name"]

                workouts.append({
                    "id": f"zepp_{epoch}",
                    "source": "zepp",
                    "manualEdited": False,
                    "includeInVo2": True,
                    "date": date_str,
                    "type": act_type,
                    "modality": modality,
                    "name": title,
                    "distanceKm": dist_km,
                    "durationMin": dur_min,
                    "elevationGainM": ele_gain,
                    "avgHr": avg_hr,
                    "maxHr": max_hr,
                    "avgPaceSecKm": avg_pace_sec_km,
                    "bestPaceSecKm": best_pace_sec_km,
                    "rpe": estimate_rpe(avg_hr, act_type),
                    "zeppKcal": kcal,
                    "notes": "",
                })

    workouts.sort(key=lambda x: (x["date"], x["id"]), reverse=True)
    out = {
        "profile": profile,
        "bodyHistory": body_history,
        "measurements": measurements,
        "dailyHealth": dict(sorted(daily_health.items())),
        "workouts": workouts,
    }
    out_path = project_dir / "zepp_data_import.json"
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    types = Counter(w["type"] for w in workouts)
    print(f"Zepp processado -> {out_path}")
    print(f"Treinos: {len(workouts)} (com FC enriquecida: {enriched_hr}) | Dias saúde: {len(daily_health)} | Pesagens: {len(body_history)}")
    for k, v in types.most_common():
        print(f"  - {k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
