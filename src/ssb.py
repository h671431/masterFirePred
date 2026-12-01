"""Henting av befolknings- og boligtall per kommune fra SSB (Statistikkbanken, PxWebApi v2).

    python -m src.ssb

Dataene er åpne (CC BY 4.0) og krever ingen nøkkel.

Kommunenumre: SSB bruker kodene som gjaldt det enkelte året (f.eks. Bergen 1201 før 2020
og 4601 fra 2020). BRIS-uttrekket bruker dagens koder for alle år. Derfor hentes tallene med
SSB sin kodeliste «Kommuner 2024, sammenslåtte tidsserier» (agg_KommSummer), der eldre
kommuner er slått sammen til dagens inndeling. Da kan tabellene kobles direkte på kommunenr.

Tabeller i DuckDB:
    ssb_befolkning - kommunenr, aar, befolkning (per 1. januar), fra tabell 07459
    ssb_boliger    - kommunenr, aar, antall boliger per bygningstype og andel småhus, fra tabell 06265

Kjente hull: Noen kommuner som ble delt eller fikk nye grenser i 2020/2024 (f.eks. Haram,
Hitra, Heim, Narvik, Hamarøy, Orkland) mangler tall for enkelte år (lagres som NULL).
BRIS-koden 1507 «Ålesund (gammel)» og Svalbard (2100) finnes ikke hos SSB.
"""

from __future__ import annotations

import io

import pandas as pd
import requests

from src import db

BASE_URL = "https://data.ssb.no/api/pxwebapi/v2/tables"
KOMMUNE_KODELISTE = "agg_KommSummer"  # Kommuner 2024, sammenslåtte tidsserier
FRA_AAR = 2016

BYGNINGSTYPER = {
    "01": "enebolig",
    "02": "tomannsbolig",
    "03": "rekkehus_smahus",
    "04": "boligblokk",
    "05": "bofellesskap",
    "999": "andre",
}


def fetch_table(table: str, value_codes: dict[str, str]) -> pd.DataFrame:
    """Hent en tabell som CSV. Variabler som ikke er med i value_codes summeres bort av SSB."""
    params = {"lang": "no", "outputFormat": "csv", f"codelist[Region]": KOMMUNE_KODELISTE}
    params.update({f"valueCodes[{k}]": v for k, v in value_codes.items()})
    r = requests.get(f"{BASE_URL}/{table}/data", params=params, timeout=120)
    r.raise_for_status()
    return pd.read_csv(io.StringIO(r.text), dtype={"Region": str})


def _years() -> str:
    return f"from({FRA_AAR})"


def _long(df: pd.DataFrame, id_cols: list[str], value_name: str) -> pd.DataFrame:
    """SSB-CSV har én kolonne per år ('Personer1 2016', ...). Gjør om til én rad per år."""
    out = df.melt(id_vars=id_cols, var_name="kol", value_name=value_name)
    out["aar"] = out["kol"].str[-4:].astype(int)
    out["kommunenr"] = out["Region"].str.removeprefix("K-")
    # Bare ekte kommunenumre (fjerner samlekoder som "21-22", "23" og "Rest")
    out = out[out["kommunenr"].str.fullmatch(r"\d{4}")]
    # SSB oppgir 0 for år der en kommune ikke kan skilles ut fra en tidligere sammenslåing
    # (f.eks. Haram 2020-2023, som da var del av Ålesund). Det er ukjent, ikke null.
    out[value_name] = out[value_name].replace(0, pd.NA).astype("Int64")
    return out.drop(columns=["kol", "Region"])


def befolkning() -> pd.DataFrame:
    raw = fetch_table("07459", {"Region": "*", "Tid": _years(), "ContentsCode": "Personer1"})
    df = _long(raw, ["Region"], "befolkning")
    return df[["kommunenr", "aar", "befolkning"]].sort_values(["kommunenr", "aar"]).reset_index(drop=True)


def boliger() -> pd.DataFrame:
    raw = fetch_table("06265", {"Region": "*", "Tid": _years(), "ContentsCode": "Boliger", "BygnType": "*"})
    raw["BygnType"] = raw["BygnType"].astype(str).str.zfill(2).map(lambda k: BYGNINGSTYPER.get(k, BYGNINGSTYPER.get(k.lstrip("0"), k)))
    df = _long(raw, ["Region", "BygnType"], "boliger")
    df = df.pivot_table(index=["kommunenr", "aar"], columns="BygnType", values="boliger", aggfunc="sum").reset_index()
    df.columns.name = None
    df["boliger_totalt"] = df[list(BYGNINGSTYPER.values())].sum(axis=1, min_count=1)
    smahus = df["enebolig"] + df["tomannsbolig"] + df["rekkehus_smahus"]
    df["andel_smahus"] = (smahus / df["boliger_totalt"]).round(4)
    return df.sort_values(["kommunenr", "aar"]).reset_index(drop=True)


def main() -> None:
    with db.connect() as con:
        print("Henter befolkning (07459) ...", flush=True)
        bef = befolkning()
        db.write_table(bef, "ssb_befolkning", con=con)
        print(f"  {len(bef):,} rader, {bef.kommunenr.nunique()} kommuner, {bef.aar.min()}-{bef.aar.max()}")

        print("Henter boliger etter bygningstype (06265) ...", flush=True)
        bol = boliger()
        db.write_table(bol, "ssb_boliger", con=con)
        print(f"  {len(bol):,} rader, {bol.kommunenr.nunique()} kommuner, {bol.aar.min()}-{bol.aar.max()}")

        # Kontroll: BRIS-kommuner som ikke finnes hos SSB
        mangler = con.execute("""
            SELECT kommunenr, any_value(kommunenavn), count(*) FROM brann
            WHERE kommunenr NOT IN (SELECT kommunenr FROM ssb_befolkning)
            GROUP BY 1 ORDER BY 3 DESC
        """).fetchall()
        if mangler:
            print("  BRIS-kommuner uten SSB-tall:", ", ".join(f"{nr} {navn} ({n} branner)" for nr, navn, n in mangler))
    print("Ferdig.")


if __name__ == "__main__":
    main()
